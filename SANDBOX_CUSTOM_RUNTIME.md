# Инструкция агенту: кастомный Starlark runtime через Sandbox

## Задача и границы

Настроить на стороне приложения исполнение Starlark через существующий `magutils.star.sandbox.Sandbox`:

- использовать собственную обёртку скрипта;
- не предоставлять скриптам функции ожидания;
- предоставить структуру `time` с `time.from_iso(iso_string)` для преобразования ISO-строки в Unix timestamp и `time.now()` для получения текущего timestamp;
- сохранить ограничения времени и памяти и восстановление workers, реализованные Sandbox.

Не изменять ядро `Runner`, `BaseCTX` или `Sandbox` ради этой настройки. Кастомный контекст, функция и шаблоны принадлежат приложению. Не добавлять дополнительные лимиты размера скрипта, входных данных, результата или вывода.

Эта инструкция проверена по текущим интерфейсам библиотеки. Пример ниже — образец интеграции, он отдельно не запускался. Агент должен добавить постоянные тесты в проект приложения и выполнить их перед заявлением о готовности.

## Точки настройки

```python
from magutils.star.sandbox import Sandbox
from magutils.star.starlark import BaseCTX, Runner
```

`Sandbox` принимает класс Runner и параметры его конструктора. Для изменения набора builtin-функций достаточно передать собственный `ctx_factory`; наследник Runner для этого не обязателен.

```python
sandbox = Sandbox(
    runner_cls=Runner,
    runner_kwargs={"ctx_factory": FilterContext},
    workers=2,
    timeout=5.0,
    memory_limit=256 * 1024**2,
    start_method="spawn",
)
```

Это значения по умолчанию: два worker, пять секунд на назначенное задание и 256 МиБ виртуального адресного пространства каждого worker через `RLIMIT_AS`. Ожидание свободного worker и первоначальный запуск пула не входят в timeout.

Контекст создаётся внутри worker. Класс контекста и Python callbacks объявлять на верхнем уровне импортируемого модуля; не использовать локальные классы и lambda как фабрику. Передавать класс, а не уже созданный контекст или Runner.

Создавать один Sandbox на срок жизни сервиса и переиспользовать его для запросов. Пул лениво запускается при первом `run()`. При остановке приложения вызвать `await sandbox.aclose()` либо использовать `async with` для ограниченного срока жизни.

## Настройка структуры time без sleep

Стандартный `BaseCTX.setup()` регистрирует `star_time` и `star_sleep`. Стандартный `DEFAULT_SETUP` строит на их основе `time.now`, `time.sleep`, `time.start`, `time.elapsed` и `star_elapsed`.

Недостаточно убрать только поле `sleep` из структуры `time`: исходная функция `star_sleep` тогда останется доступна напрямую.

Переопределить `BaseCTX.setup()` и **не вызывать `super().setup()`**. Зарегистрировать только нужные приложению функции. Обязательно инициализировать `input` и `results`, которые использует существующий Runner. Передавать свой `setup` при каждом вызове `run()`, чтобы стандартная настройка времени не подставлялась автоматически.

В примере оставлены `print` и регулярные выражения. Структура `time` содержит только `from_iso` и `now`; функции ожидания и стандартные `start`/`elapsed` не добавляются. Политика `print` — отдельное решение приложения.

## Контракт time.from_iso()

Предлагаемый явный контракт для этой интеграции:

- вход — ISO-строка даты и времени с часовым поясом: `2026-12-03T10:00:00Z`, `2026-12-03T13:00:00+03:00`, допускаются доли секунды;
- выход — Unix timestamp в **секундах**, Python `float`, включая долю секунды;
- разные смещения одного момента дают одинаковый результат;
- строка без часового пояса, дата без времени, неверная строка или неверный тип дают ошибку;
- `None` не преобразуется: скрипт отдельно обрабатывает отсутствующее значение;
- локальный часовой пояс машины не используется.

Строгая политика для дат без часового пояса выбрана здесь явно, а не следует из устройства Sandbox. Если приложение должно принимать такие значения, отдельно согласовать правило, например «считать UTC», и закрепить его тестами. Не вызывать `.timestamp()` у naive datetime: результат будет зависеть от окружения.

Python `datetime.fromisoformat()` определяет принимаемые варианты синтаксиса; это не отдельный строгий валидатор RFC 3339. Python проекта — 3.12+, поддерживает суффикс `Z`.

## Контракт time.now()

`time.now()` не принимает аргументов и возвращает текущее системное Unix-время в секундах (`float`), через Python `time.time()`. Единицы и точка отсчёта совпадают с `time.from_iso()`, поэтому их результаты можно сравнивать напрямую. Это системные часы, не монотонный таймер: не использовать их для измерения длительности или контроля timeout. Повторные вызовы не обязаны давать одно и то же значение.

Внутренние имена `star_time_from_iso` и `star_time_now` также существуют в модуле; публичный интерфейс для генерируемых скриптов — `time.from_iso` и `time.now`. Регистрация `star_sleep` отсутствует.

## Пример модуля приложения

Например, сохранить следующий код в импортируемом `filter_runtime.py`. Это новый модуль приложения, не правка `magutils`.

```python
import re
import time as python_time
from datetime import datetime as PythonDateTime

from magutils.star.sandbox import Sandbox
from magutils.star.starlark import BaseCTX, Runner


def iso_timestamp(value: str) -> float:
    if not isinstance(value, str):
        raise TypeError("time.from_iso() expects an ISO string")
    parsed = PythonDateTime.fromisoformat(value)
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("time.from_iso() requires an explicit timezone")
    return parsed.timestamp()


class FilterContext(BaseCTX):
    def setup(self):
        # Не вызываем super(): он зарегистрировал бы star_sleep/star_time.
        self.mod.add_callable("print", self.print)
        self.mod.add_callable("star_re_findall", re.findall)
        self.mod.add_callable("star_re_search", self.re_search)
        self.mod.add_callable("star_time_from_iso", iso_timestamp)
        self.mod.add_callable("star_time_now", python_time.time)
        self.mod["input"] = {}
        self.mod["results"] = {}


FILTER_SETUP = """
re = struct(
    findall = star_re_findall,
    search = star_re_search
)
time = struct(
    from_iso = star_time_from_iso,
    now = star_time_now
)
"""

FILTER_WRAPPER = """
{setup}

def process(input):
{script}

results = process(input)
"""


def create_sandbox() -> Sandbox:
    return Sandbox(
        runner_cls=Runner,
        runner_kwargs={"ctx_factory": FilterContext},
    )


async def execute_filter(sandbox: Sandbox, script: str, data):
    response = await sandbox.run(
        script,
        data,
        wrapper=FILTER_WRAPPER,
        setup=FILTER_SETUP,
    )
    # При ошибке обращение к result поднимает сохранённое исключение.
    return response.result
```

`FILTER_WRAPPER` принимает тело функции со своими `return`, а не одиночное выражение. Runner сам добавляет отступы для `{script}`. Эта обёртка возвращает значение непосредственно; для фильтра ожидается список записей.

Не предварительно форматировать шаблон и не передавать результат `Runner.build_wrapper()` вместо сырого шаблона. Литералы `{` и `}` в самом шаблоне обёртки нужно удваивать по правилам `str.format`; в пользовательском скрипте этого делать не требуется.

**Передавать `wrapper` и `setup` именно в `sandbox.run()`.** Настройка `runner_kwargs["wrapper"]` сама по себе не меняет defaults последующих `run()`. При необходимости закрепить эти параметры за приложением использовать функцию вроде `execute_filter()` выше.

## Пример сравнения дат внутри Starlark

```python
SCRIPT = '''
cutoff = time.from_iso(input["cutoff"])
return [
    row
    for row in input["rows"]
    if row.get("due_at") != None
    and time.from_iso(row["due_at"]) >= cutoff
    and row["status"] in ["active", "paused"]
]
'''
```

Обе стороны сравнения превращаются в числа. В частности, допустима форма `time.from_iso(row['due_at']) >= time.from_iso('2026-12-03T10:00:00Z')`. В примере общий порог вычисляется один раз на вызов.

Пример отдельного запуска из `.py` файла:

```python
import asyncio

from filter_runtime import create_sandbox, execute_filter


async def main():
    script = '''
cutoff = time.from_iso(input["cutoff"])
return [
    row for row in input["rows"]
    if row.get("due_at") != None
    and time.from_iso(row["due_at"]) >= cutoff
]
'''
    data = {
        "cutoff": "2026-12-03T10:00:00Z",
        "rows": [
            {"id": "1", "due_at": "2026-12-03T13:00:00+03:00"},
            {"id": "2", "due_at": "2026-12-03T09:30:00Z"},
            {"id": "3", "due_at": None},
        ],
    }
    async with create_sandbox() as sandbox:
        rows = await execute_filter(sandbox, script, data)
        assert [row["id"] for row in rows] == ["1"]


if __name__ == "__main__":
    asyncio.run(main())
```

Для `spawn` нужен импортируемый основной модуль и защита запуска `if __name__ == '__main__'`. В асинхронном сервисе жизненным циклом Sandbox управляет startup/shutdown приложения; не создавать пул заново на каждый запрос.

Для отбора просроченных записей скрипт может получить текущее время сам. Вычислять его один раз перед фильтрацией, чтобы все строки сравнивались с одним моментом:

```python
SCRIPT_OVERDUE = '''
now = time.now()
return [
    row for row in input["rows"]
    if row.get("due_at") != None
    and time.from_iso(row["due_at"]) < now
]
'''
```

Для воспроизводимого теста или запроса с фиксированным опорным моментом по-прежнему можно передавать `cutoff` через входные данные.

## Проверки, обязательные перед передачей результата

Добавить **постоянные pytest-тесты проекта приложения**, которые собираются штатным pytest и CI. Временная проба в `/tmp` не заменяет эти тесты.

1. Реальный вызов через `Sandbox`, собственный контекст и обёртку; результат примера — запись `1`.
2. `time.from_iso('1970-01-01T00:00:00Z') == 0`, чтобы зафиксировать единицы измерения.
3. Равенство timestamp для `2026-12-03T10:00:00Z` и `2026-12-03T13:00:00+03:00`.
4. Сравнение, в котором лексикографический порядок ошибочен: `2026-12-03T09:30:00Z` позже `2026-12-03T10:00:00+01:00`. Проверить обе формы: преобразование обеих сторон прямо в условии и заранее рассчитанный cutoff.
5. Доли секунды сравниваются корректно; `>=` включает точное равенство.
6. Неверный формат и строка без часового пояса возвращают ошибку скрипта; `None` исключается фильтром до вызова `time.from_iso()`.
7. Отдельные скрипты с `time.sleep(1)`, `star_sleep(1)`, `star_time()` и `star_elapsed()` завершаются ошибкой отсутствующего имени или атрибута. Старые `datetime(...)` и `time.datetime(...)` также не предоставляются. Проверить реальные вызовы, а не только текст шаблона.
8. Регулярные выражения и `print`, если они нужны приложению, продолжают работать.
9. После ошибочного скрипта следующий корректный вызов того же Sandbox успешен; пул корректно закрывается.
10. Реальный вызов `time.now()` возвращает секунды Unix-времени между отметками `time.time()` родителя до и после вызова (при отсутствии коррекции системных часов). Проверить сравнение с `time.from_iso()` на заведомо прошлой и будущей дате; не требовать побитового равенства двух чтений текущего времени.
11. В отчёте указать точные команды, число новых тестов и результат штатного набора. Не выдавать прохождение прежних тестов magutils за проверку этой интеграции.

Наличие ограничения времени и памяти не означает файловой или сетевой изоляции Python callbacks. В этом runtime регистрируются только явно необходимые приложению функции.
