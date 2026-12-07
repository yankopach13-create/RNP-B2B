"""Блок «Мастер файл»: категория из столбца справочника и суммы по клиенту."""

from __future__ import annotations

import re
from collections import defaultdict
from datetime import datetime

import pandas as pd

from features.data_prep import (
    FALLBACK_SUBCATEGORY,
    LEVEL4_EMPTY_MARKERS,
    PRODUCT_COLUMNS,
    _build_categories_map,
    _normalise_category_name,
    _normalise_product_columns,
    _rename_product_level_columns,
    apply_non_excise_liquid_margin,
    liquid_margin_adjustment,
    merge_product_categories,
)
from features.render import _format_money_compact, _format_quantity_compact

MASTER_CATEGORY_COLUMN = "Мастер файл"
CLIENT_BLOCK_CATEGORY_COLUMN = "Клиентский блок"
# Пустые заголовки-разделители для вставки таблицы в Excel. Символы разные,
# чтобы имена столбцов не совпали, и на экране они не видны.
COLUMN_GAP_BEFORE_PERIOD = "\u00a0"
COLUMN_GAP_BEFORE_CATEGORY = "\u200b"

MASTER_TABLE_COLUMNS = [
    "Клиент",
    COLUMN_GAP_BEFORE_PERIOD,
    "Месяц",
    "Неделя",
    "Продажи с НДС",
    "Маржа",
    "Количество",
    COLUMN_GAP_BEFORE_CATEGORY,
    "Категория товара",
]

_EMPTY_COUNTERPARTY_GROUPS = frozenset({"", "-", "—", "–", "―", "‑"})
_REQUIRED_COLUMNS = (
    "Клиент",
    "Группа контрагентов",
    "Товар ур.3",
    "Товар ур.4",
    "Месяц",
    "Продажи с НДС",
    "Маржа",
    "Количество",
)
_LEVEL3_HEADER_KEYS = frozenset(
    {"товар ур.3", "товар ур. 3", "товар3", "товар 3", "товар.ур.3"}
)
_LEVEL4_HEADER_KEYS = frozenset(
    {"товар ур.4", "товар ур. 4", "товар4", "товар 4", "товар.ур.4", "товар ур4"}
)


def find_labeled_column(df: pd.DataFrame, label: str) -> str | None:
    """Имя столбца справочника с заданным заголовком, без учёта регистра."""
    if df is None:
        return None
    for col in df.columns:
        if str(col).strip().casefold() == label.casefold():
            return str(col)
    return None


def find_master_category_column(df: pd.DataFrame) -> str | None:
    """Имя столбца «Мастер файл» в справочнике категорий."""
    return find_labeled_column(df, MASTER_CATEGORY_COLUMN)


def find_client_block_category_column(df: pd.DataFrame) -> str | None:
    """Имя столбца «Клиентский блок» в справочнике категорий."""
    return find_labeled_column(df, CLIENT_BLOCK_CATEGORY_COLUMN)


def _labeled_category_options(categories_df: pd.DataFrame, label: str) -> list[str]:
    """Уникальные непустые значения столбца справочника для списка в форме."""
    column = find_labeled_column(categories_df, label)
    if column is None:
        return []
    values_column = categories_df[column]
    if isinstance(values_column, pd.DataFrame):
        values_column = values_column.iloc[:, 0]
    values = values_column.fillna("").astype(str).str.strip()
    cleaned = {
        value
        for value in values.tolist()
        if value and value.casefold() not in {"nan", "none"}
    }
    return sorted(cleaned)


def master_category_options(categories_df: pd.DataFrame) -> list[str]:
    """Уникальные непустые значения столбца «Мастер файл» для списка в форме."""
    return _labeled_category_options(categories_df, MASTER_CATEGORY_COLUMN)


def client_block_category_options(categories_df: pd.DataFrame) -> list[str]:
    """Уникальные непустые значения столбца «Клиентский блок» для списка в форме."""
    return _labeled_category_options(categories_df, CLIENT_BLOCK_CATEGORY_COLUMN)


def build_master_file_table(
    master_df: pd.DataFrame,
    categories_df: pd.DataFrame,
    week_number: int | None,
    excise_level3_keys: set[str] | None = None,
    sales_df: pd.DataFrame | None = None,
) -> tuple[pd.DataFrame, float, float]:
    """Суммы по конечному клиенту, месяцу, неделе и категории мастер-файла.

    Второй и третий элементы — штуки и сумма вычета маржи по жидкостям 25 мл.

    Конечный клиент — «Группа контрагентов», если она заполнена, иначе «Клиент».
    Месяц и неделя берутся из мастер-файла. Если недели в файле нет,
    все строки получают номер из поля «Актуальная неделя».
    «Товар ур.2» в мастере нет: он подставляется из продаж по клиенту,
    группе контрагентов, ур.3 и ур.4. Категория тогда ищется по трём уровням.
    Если ур.2 один и категория по нему не нашлась, остаётся поиск по ур.3 и ур.4.
    Несколько разных ур.2 дают категорию только когда она у всех одна.
    excise_level3_keys: названия ур.3 с верной маржой. None — маржу не менять.
    Иначе для «Жидкость 25 мл, шт.» вне листа «Акцизные» из маржи вычитается
    4,25 за штуку до суммирования, как в файле продаж.
    """
    if master_df is None or master_df.empty:
        return pd.DataFrame(columns=MASTER_TABLE_COLUMNS), 0.0, 0.0

    prepared = _prepare_master_frame(master_df)
    missing = [col for col in _REQUIRED_COLUMNS if col not in prepared.columns]
    if missing:
        raise ValueError(
            "В мастер-файле нет столбцов: " + ", ".join(missing) + "."
        )

    category_column = find_master_category_column(categories_df)
    if category_column is None:
        raise ValueError(
            "В справочнике категорий нет столбца «Мастер файл»."
        )

    level2_values, categories = _master_rows_with_sales_level2(
        prepared,
        categories_df,
        sales_df,
    )
    prepared = prepared.copy()
    prepared["Товар ур.2"] = level2_values
    margin = _coerce_numbers(_column_series(prepared, "Маржа"))
    quantity = _coerce_numbers(_column_series(prepared, "Количество"))
    adjusted_qty = 0.0
    adjusted_amount = 0.0
    clients = _resolved_client_name(prepared)
    if excise_level3_keys is not None:
        margin, adjusted_qty, adjusted_amount = _adjust_master_liquid_margin(
            prepared,
            margin,
            quantity,
            categories_df,
            excise_level3_keys,
            keep_mask=clients.ne(""),
        )
    frame = pd.DataFrame(
        {
            "Клиент": clients,
            "Месяц": prepared["Месяц"].map(_month_label),
            "Неделя": _master_week_labels(prepared, week_number).tolist(),
            "Продажи с НДС": _coerce_numbers(
                _column_series(prepared, "Продажи с НДС")
            ),
            "Маржа": margin,
            "Количество": quantity,
            "Категория товара": categories,
        }
    )
    frame = frame[frame["Клиент"].ne("")]
    if frame.empty:
        return pd.DataFrame(columns=MASTER_TABLE_COLUMNS), 0.0, 0.0

    grouped = frame.groupby(
        ["Клиент", "Месяц", "Неделя", "Категория товара"],
        dropna=False,
        as_index=False,
    )[["Продажи с НДС", "Маржа", "Количество"]].sum()
    grouped["_month_sort"] = grouped["Месяц"].map(_month_sort_value)
    grouped["_week_sort"] = pd.to_numeric(grouped["Неделя"], errors="coerce")
    grouped = grouped.sort_values(
        ["Клиент", "_month_sort", "_week_sort", "Категория товара"],
        kind="stable",
    )
    return pd.DataFrame(
        {
            "Клиент": grouped["Клиент"],
            COLUMN_GAP_BEFORE_PERIOD: "",
            "Месяц": grouped["Месяц"],
            "Неделя": grouped["Неделя"],
            "Продажи с НДС": grouped["Продажи с НДС"].map(_format_money_cell),
            "Маржа": grouped["Маржа"].map(_format_money_cell),
            "Количество": grouped["Количество"].map(_format_quantity_cell),
            COLUMN_GAP_BEFORE_CATEGORY: "",
            "Категория товара": grouped["Категория товара"],
        }
    ).reset_index(drop=True), adjusted_qty, adjusted_amount


def _adjust_master_liquid_margin(
    prepared: pd.DataFrame,
    margin: pd.Series,
    quantity: pd.Series,
    categories_df: pd.DataFrame,
    excise_level3_keys: set[str],
    keep_mask: pd.Series | None = None,
) -> tuple[pd.Series, float, float]:
    """Вычитает 4,25 за штуку у неакцизных жидкостей 25 мл до группировки.

    Категория — «Категория агрег.» из справочника продаж, не подпись «Мастер файл».
    Если сопоставление сбило число строк, маржа остаётся как в файле.
    Возвращает маржу, число штук и сумму вычета по строкам keep_mask.
    """
    products = prepared.copy()
    if "Товар ур.2" not in products.columns:
        products["Товар ур.2"] = ""
    products = _normalise_product_columns(products)
    work = pd.DataFrame(
        {
            "Товар ур.2": _column_series(products, "Товар ур.2").to_numpy(),
            "Товар ур.3": _column_series(products, "Товар ур.3").to_numpy(),
            "Товар ур.4": _column_series(products, "Товар ур.4").to_numpy(),
            "Маржа": margin.to_numpy(),
            "Количество": quantity.to_numpy(),
        }
    )
    categories_map = _build_categories_map(categories_df)
    categories_map["Категория агрег."] = (
        categories_map["Категория raw"]
        .fillna(FALLBACK_SUBCATEGORY)
        .map(lambda name: _normalise_category_name(str(name)))
    )
    merged = merge_product_categories(
        work,
        categories_map,
        value_cols=("Категория агрег.",),
    )
    merged["Категория агрег."] = (
        merged["Категория агрег."]
        .fillna(FALLBACK_SUBCATEGORY)
        .map(lambda name: _normalise_category_name(str(name)))
    )
    visible = merged
    if keep_mask is not None and len(keep_mask) == len(merged):
        visible = merged.loc[keep_mask.to_numpy()].copy()
    adjusted_qty, adjusted_amount = liquid_margin_adjustment(
        visible, excise_level3_keys
    )
    adjusted = apply_non_excise_liquid_margin(merged, excise_level3_keys)
    if len(adjusted) != len(margin):
        return margin, 0.0, 0.0
    return (
        pd.Series(adjusted["Маржа"].to_numpy(), index=margin.index),
        adjusted_qty,
        adjusted_amount,
    )


def _prepare_master_frame(master_df: pd.DataFrame) -> pd.DataFrame:
    """Находит строку заголовков и оставляет по одному столбцу с каждым именем."""
    prepared = master_df.copy()
    prepared.columns = [_header_text(col) for col in prepared.columns]
    prepared = _promote_header_row(prepared)
    prepared = _drop_duplicate_columns(prepared)
    return _rename_product_level_columns(prepared)


def _header_text(value: object) -> str:
    if value is None or (isinstance(value, float) and pd.isna(value)):
        return ""
    return str(value).strip()


def _promote_header_row(df: pd.DataFrame) -> pd.DataFrame:
    """Если первая строка — шапка отчёта, берёт заголовки из строки с названиями столбцов."""
    if _has_required_columns(df):
        return df
    limit = min(20, len(df))
    for index in range(limit):
        headers = [_header_text(value) for value in df.iloc[index].tolist()]
        if not _row_has_required_headers(headers):
            continue
        body = df.iloc[index + 1 :].copy()
        width = body.shape[1]
        body.columns = (headers + [""] * width)[:width]
        return body.reset_index(drop=True)
    return df


def _has_required_columns(df: pd.DataFrame) -> bool:
    return all(column in df.columns for column in _REQUIRED_COLUMNS)


def _row_has_required_headers(headers: list[str]) -> bool:
    folded = {header.casefold() for header in headers if header}
    has_levels = bool(folded & _LEVEL3_HEADER_KEYS) and bool(folded & _LEVEL4_HEADER_KEYS)
    return {"клиент", "продажи с ндс"} <= folded and has_levels


def _drop_duplicate_columns(df: pd.DataFrame) -> pd.DataFrame:
    """Повторяющиеся заголовки Excel оставляет один раз, иначе столбец читается как таблица."""
    seen: set[str] = set()
    keep: list[int] = []
    for index, name in enumerate(df.columns):
        if name in seen:
            continue
        seen.add(str(name))
        keep.append(index)
    if len(keep) == len(df.columns):
        return df
    trimmed = df.iloc[:, keep].copy()
    trimmed.columns = [df.columns[index] for index in keep]
    return trimmed


def _column_series(df: pd.DataFrame, name: str) -> pd.Series:
    """Один столбец. При дубле заголовка берётся первый."""
    value = df[name]
    if isinstance(value, pd.DataFrame):
        value = value.iloc[:, 0]
    return value


def _coerce_numbers(series: pd.Series | None) -> pd.Series:
    """Числа из Excel, в том числе текст вида «1 234,50». Сбой разбора даёт 0."""
    if series is None:
        return pd.Series(dtype="float64")
    if isinstance(series, pd.DataFrame):
        series = series.iloc[:, 0]
    parsed = series.map(_parse_number_text)
    try:
        numbers = pd.to_numeric(parsed, errors="coerce")
    except (TypeError, ValueError):
        numbers = pd.Series(0.0, index=series.index)
    return numbers.fillna(0.0).astype(float)


def _parse_number_text(value: object) -> object:
    if value is None or (isinstance(value, float) and pd.isna(value)):
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return value
    if isinstance(value, (pd.Timestamp, datetime)):
        return None
    text = str(value).strip().replace("\u00a0", "").replace(" ", "")
    if not text or text.casefold() in {"nan", "none", "<na>", "nat"}:
        return None
    if text.count(",") == 1 and "." not in text:
        text = text.replace(",", ".")
    else:
        text = text.replace(",", "")
    return text


def _format_money_cell(value: object) -> str:
    return _format_money_compact(_as_float(value))


def _format_quantity_cell(value: object) -> str:
    return _format_quantity_compact(_as_float(value))


def _as_float(value: object) -> float:
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0.0
    if pd.isna(number):
        return 0.0
    return number


def _resolved_client_name(df: pd.DataFrame) -> pd.Series:
    """Группа контрагентов, если она задана, иначе клиент."""
    clients = df["Клиент"].fillna("").astype(str).str.strip()
    groups = df["Группа контрагентов"].fillna("").astype(str).str.strip()
    use_group = ~groups.isin(_EMPTY_COUNTERPARTY_GROUPS)
    return groups.where(use_group, clients)


_LEVEL_KEY_EMPTY = frozenset({"", "__none__", "nan", "none", "<na>", "nat"})
_INTEGER_TEXT = re.compile(r"[+-]?\d+[.,]0+")


class _MasterCategoryLookup:
    """Категория «Мастер файл» по ур.3 и ур.4. Ур.2 в файле нет и не используется.

    Точная пара с несколькими разными категориями и запасной ключ с разными
    категориями не заполняются: без однозначного значения строка остаётся пустой.
    """

    def __init__(
        self,
        by_pair: dict[tuple[str, str], str],
        ambiguous_pairs: set[tuple[str, str]],
        by_level3: dict[str, str],
        by_level3_blank_level4: dict[str, str],
    ) -> None:
        self._by_pair = by_pair
        self._ambiguous_pairs = ambiguous_pairs
        self._by_level3 = by_level3
        self._by_level3_blank_level4 = by_level3_blank_level4

    def resolve(self, level3: object, level4: object) -> str:
        """Категория строки мастер-файла. Пустая строка — совпадения нет или оно спорное."""
        level3_key = _master_level3_key(level3)
        level4_key = _master_level4_key(level4)
        if not level3_key and not level4_key:
            return ""
        pair = (level3_key, level4_key)
        if pair in self._ambiguous_pairs:
            return ""
        exact = self._by_pair.get(pair)
        if exact is not None:
            return exact
        if not level4_key:
            return self._by_level3.get(level3_key, "")
        return self._by_level3_blank_level4.get(level3_key, "")


def _master_category_lookup(categories_df: pd.DataFrame) -> _MasterCategoryLookup:
    """Словарь категорий «Мастер файл» без учёта ур.2.

    Одна и та же пара ур.3 + ур.4 с одинаковой категорией на разных ур.2
    считается одним значением. Разные категории на одном ключе не выбираются.
    """
    empty = _MasterCategoryLookup({}, set(), {}, {})
    if categories_df is None or categories_df.empty:
        return empty
    prepared = categories_df.copy()
    prepared.columns = [str(col).strip() for col in prepared.columns]
    prepared = _rename_product_level_columns(prepared)
    column = find_labeled_column(prepared, MASTER_CATEGORY_COLUMN)
    if (
        column is None
        or "Товар ур.3" not in prepared.columns
        or "Товар ур.4" not in prepared.columns
    ):
        return empty

    pair_categories: dict[tuple[str, str], set[str]] = defaultdict(set)
    level3_categories: dict[str, set[str]] = defaultdict(set)
    blank_level4_categories: dict[str, set[str]] = defaultdict(set)
    level3_values = _column_series(prepared, "Товар ур.3").tolist()
    level4_values = _column_series(prepared, "Товар ур.4").tolist()
    category_values = _column_series(prepared, column).tolist()
    for level3, level4, raw_category in zip(level3_values, level4_values, category_values):
        category = _category_cell_text(raw_category)
        level3_key = _master_level3_key(level3)
        level4_key = _master_level4_key(level4)
        if not category or (not level3_key and not level4_key):
            continue
        pair_categories[(level3_key, level4_key)].add(category)
        if level3_key:
            level3_categories[level3_key].add(category)
            if not level4_key:
                blank_level4_categories[level3_key].add(category)

    by_pair = {
        pair: next(iter(categories))
        for pair, categories in pair_categories.items()
        if len(categories) == 1
    }
    ambiguous_pairs = {
        pair for pair, categories in pair_categories.items() if len(categories) > 1
    }
    by_level3 = {
        level3: next(iter(categories))
        for level3, categories in level3_categories.items()
        if len(categories) == 1
    }
    by_level3_blank_level4 = {
        level3: next(iter(categories))
        for level3, categories in blank_level4_categories.items()
        if len(categories) == 1
    }
    return _MasterCategoryLookup(
        by_pair,
        ambiguous_pairs,
        by_level3,
        by_level3_blank_level4,
    )


def _master_level3_key(value: object) -> str:
    """Ключ ур.3: без регистра и лишних пробелов, число Excel без хвоста .0."""
    text = _master_product_text(value).casefold()
    if text in _LEVEL_KEY_EMPTY:
        return ""
    return text


def _master_level4_key(value: object) -> str:
    """Ключ ур.4. Прочерки и пустые значения не отличаются друг от друга."""
    text = _master_product_text(value).casefold()
    if text in _LEVEL_KEY_EMPTY:
        return ""
    if text in {marker.casefold() for marker in LEVEL4_EMPTY_MARKERS}:
        return ""
    return text


def _master_product_text(value: object) -> str:
    """Текст товарного уровня для сравнения справочника и мастер-файла."""
    if value is None or (isinstance(value, float) and pd.isna(value)):
        return ""
    if isinstance(value, bool):
        return ""
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if value.is_integer():
            return str(int(value))
        return format(value, "f").rstrip("0").rstrip(".")
    converted = _numpy_scalar(value)
    if converted is not None:
        return _master_product_text(converted)
    text = " ".join(str(value).replace("\u00a0", " ").split())
    numeric = text.replace(" ", "")
    matched = _INTEGER_TEXT.fullmatch(numeric)
    if matched is None:
        return text
    digits = matched.group(0)
    separator = "," if "," in digits else "."
    head, _tail = digits.split(separator, 1)
    return head[1:] if head.startswith("+") else head


def _numpy_scalar(value: object) -> int | float | None:
    """Число numpy в обычный int или float. Прочий объект не меняется."""
    item = getattr(value, "item", None)
    if not callable(item) or isinstance(value, str):
        return None
    try:
        converted = item()
    except (TypeError, ValueError):
        return None
    if isinstance(converted, bool) or not isinstance(converted, (int, float)):
        return None
    return converted


def _master_rows_with_sales_level2(
    prepared: pd.DataFrame,
    categories_df: pd.DataFrame,
    sales_df: pd.DataFrame | None,
) -> tuple[pd.Series, list[str]]:
    """Ур.2 из продаж и категория «Мастер файл» для каждой строки мастера.

    Ур.2 для маржи заполняется только когда у ключа он один.
    Категория по нескольким ур.2 ставится, если у всех вариантов она одна.
    """
    pair_lookup = _master_category_lookup(categories_df)
    options = _sales_level2_options(sales_df)
    keys = _product_join_keys(prepared)
    level3_values = _column_series(prepared, "Товар ур.3").tolist()
    level4_values = _column_series(prepared, "Товар ур.4").tolist()
    level2_for_margin: list[str] = []
    triple_rows: list[tuple[int, str, object, object]] = []
    for position, (key, level3, level4) in enumerate(
        zip(keys, level3_values, level4_values)
    ):
        variants = options.get(key, set())
        if len(variants) == 1:
            level2_for_margin.append(next(iter(variants)))
        else:
            level2_for_margin.append("")
        for level2 in variants:
            triple_rows.append((position, level2, level3, level4))

    triple_categories = _categories_by_triple(triple_rows, categories_df)
    categories: list[str] = []
    for position, level3, level4 in zip(range(len(keys)), level3_values, level4_values):
        found = triple_categories.get(position)
        if found is None:
            categories.append(pair_lookup.resolve(level3, level4))
            continue
        unique = {category for category in found if category}
        if len(unique) == 1:
            categories.append(next(iter(unique)))
            continue
        if len(unique) > 1:
            categories.append("")
            continue
        categories.append(pair_lookup.resolve(level3, level4))
    return (
        pd.Series(level2_for_margin, index=prepared.index, dtype="string"),
        categories,
    )


def _sales_level2_options(
    sales_df: pd.DataFrame | None,
) -> dict[tuple[str, str, str, str], set[str]]:
    """Ур.2 продаж по клиенту, группе контрагентов, ур.3 и ур.4."""
    prepared = _prepare_sales_frame(sales_df)
    if prepared is None:
        return {}
    options: dict[tuple[str, str, str, str], set[str]] = defaultdict(set)
    level2_values = _column_series(prepared, "Товар ур.2").tolist()
    for key, level2 in zip(_product_join_keys(prepared), level2_values):
        if not key[0] and not key[2] and not key[3]:
            continue
        options[key].add(_level2_token(level2))
    return options


def _prepare_sales_frame(sales_df: pd.DataFrame | None) -> pd.DataFrame | None:
    """Продажи с уровнями товара. Без ур.2 присоединять нечего."""
    if sales_df is None or sales_df.empty:
        return None
    prepared = _prepare_master_frame(sales_df)
    if "Клиент" not in prepared.columns:
        return None
    if any(column not in prepared.columns for column in ("Товар ур.2", "Товар ур.3", "Товар ур.4")):
        return None
    if "Группа контрагентов" not in prepared.columns:
        prepared = prepared.copy()
        prepared["Группа контрагентов"] = ""
    return prepared


def _product_join_keys(df: pd.DataFrame) -> list[tuple[str, str, str, str]]:
    """Ключ строки, общий для продаж и мастер-файла."""
    clients = _column_series(df, "Клиент").map(_join_party_text)
    if "Группа контрагентов" in df.columns:
        groups = _column_series(df, "Группа контрагентов").map(_join_group_text)
    else:
        groups = pd.Series("", index=df.index)
    level3 = _column_series(df, "Товар ур.3").map(_master_level3_key)
    level4 = _column_series(df, "Товар ур.4").map(_master_level4_key)
    return list(zip(clients.tolist(), groups.tolist(), level3.tolist(), level4.tolist()))


def _join_party_text(value: object) -> str:
    """Имя клиента для соединения файлов: без регистра и лишних пробелов."""
    text = _master_product_text(value).casefold()
    if text in _LEVEL_KEY_EMPTY:
        return ""
    return text


def _join_group_text(value: object) -> str:
    """Группа контрагентов. Прочерк считается пустой группой."""
    text = _join_party_text(value)
    if text in {marker.casefold() for marker in _EMPTY_COUNTERPARTY_GROUPS}:
        return ""
    return text


def _level2_token(value: object) -> str:
    """Текст ур.2 как в справочнике: крайние пробелы сняты, регистр сохранён."""
    if value is None or (isinstance(value, float) and pd.isna(value)):
        return ""
    return str(value).strip()


def _categories_by_triple(
    rows: list[tuple[int, str, object, object]],
    categories_df: pd.DataFrame,
) -> dict[int, list[str]]:
    """Категория «Мастер файл» по ур.2 + ур.3 + ур.4 для строк мастера."""
    found: dict[int, list[str]] = defaultdict(list)
    if not rows:
        return found
    lookup = _master_product_category_frame(categories_df)
    if lookup.empty:
        return found
    products = pd.DataFrame(
        {
            "Товар ур.2": [level2 for _position, level2, _level3, _level4 in rows],
            "Товар ур.3": [level3 for _position, _level2, level3, _level4 in rows],
            "Товар ур.4": [level4 for _position, _level2, _level3, level4 in rows],
        }
    )
    products = _normalise_product_columns(products)
    merged = merge_product_categories(
        products,
        lookup,
        value_cols=(MASTER_CATEGORY_COLUMN,),
    )
    categories = _column_series(merged, MASTER_CATEGORY_COLUMN).map(_category_cell_text)
    for (position, _level2, _level3, _level4), category in zip(rows, categories.tolist()):
        found[position].append(category)
    return found


def _master_product_category_frame(categories_df: pd.DataFrame) -> pd.DataFrame:
    """Строки справочника с непустым «Мастер файл» и нормализованными уровнями товара."""
    columns = PRODUCT_COLUMNS + [MASTER_CATEGORY_COLUMN]
    empty = pd.DataFrame(columns=columns)
    if categories_df is None or categories_df.empty:
        return empty
    if find_master_category_column(categories_df) is None:
        return empty
    prepared = categories_df.copy()
    prepared.columns = [str(col).strip() for col in prepared.columns]
    prepared = _normalise_product_columns(_rename_product_level_columns(prepared))
    column = find_master_category_column(prepared)
    if column is None or any(name not in prepared.columns for name in PRODUCT_COLUMNS):
        return empty
    cleaned = _column_series(prepared, column).map(_category_cell_text)
    filled = prepared.loc[cleaned.ne("")].copy()
    if filled.empty:
        return empty
    filled[MASTER_CATEGORY_COLUMN] = cleaned.loc[filled.index].to_numpy()
    return filled[columns].drop_duplicates(subset=PRODUCT_COLUMNS, keep="first")


def _master_week_labels(df: pd.DataFrame, week_number: int | None) -> pd.Series:
    """Неделя из столбца файла. Пустая ячейка берёт номер из поля ввода."""
    fallback = "" if week_number is None else str(int(week_number))
    column = _find_week_column(df)
    if column is None:
        return pd.Series(fallback, index=df.index, dtype="string")
    labels = _column_series(df, column).map(_week_label)
    if fallback:
        labels = labels.where(labels.ne(""), fallback)
    return labels


def _find_week_column(df: pd.DataFrame) -> str | None:
    """Столбец «Неделя» без учёта регистра."""
    for column in df.columns:
        if str(column).strip().casefold() == "неделя":
            return str(column)
    return None


def _week_label(value: object) -> str:
    """Номер недели из ячейки Excel. Пустая ячейка — пустая строка."""
    if value is None or (isinstance(value, float) and pd.isna(value)):
        return ""
    if isinstance(value, bool):
        return ""
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if value.is_integer():
            return str(int(value))
        return ""
    converted = _numpy_scalar(value)
    if converted is not None:
        return _week_label(converted)
    text = str(value).strip()
    if not text or text.casefold() in {"nan", "none", "<na>", "nat"}:
        return ""
    if text.endswith(".0") and text[:-2].isdigit():
        return text[:-2]
    return text


def map_client_block_categories(
    sales_df: pd.DataFrame,
    categories_df: pd.DataFrame,
) -> pd.Series:
    """Категория столбца «Клиентский блок» для строк продаж.

    Сначала «Товар ур.2» + «Товар ур.3» + «Товар ур.4».
    Если ур.4 пустой или прочерк — по ур.2 и ур.3 среди таких же строк справочника.
    Если ур.4 заполнен и точной тройки нет — только по ур.4.
    Пустые ячейки столбца пропускаются, остаётся первое непустое значение.
    Нет совпадения — пустая строка.
    """
    empty = pd.Series("", index=sales_df.index, dtype="string")
    if sales_df is None or sales_df.empty:
        return empty
    lookup = _client_block_category_lookup(categories_df)
    if lookup.empty:
        return empty

    sales = _normalise_product_columns(_rename_product_level_columns(sales_df.copy()))
    if any(column not in sales.columns for column in PRODUCT_COLUMNS):
        return empty

    merged = merge_product_categories(
        sales,
        lookup,
        value_cols=(CLIENT_BLOCK_CATEGORY_COLUMN,),
    )
    categories = (
        merged[CLIENT_BLOCK_CATEGORY_COLUMN].fillna("").astype(str).str.strip()
    )
    categories.index = sales_df.index
    return categories


def _client_block_category_lookup(categories_df: pd.DataFrame) -> pd.DataFrame:
    """Строки справочника с непустым «Клиентский блок» и нормализованными уровнями товара."""
    columns = PRODUCT_COLUMNS + [CLIENT_BLOCK_CATEGORY_COLUMN]
    empty = pd.DataFrame(columns=columns)
    if categories_df is None or categories_df.empty:
        return empty
    if find_client_block_category_column(categories_df) is None:
        return empty

    prepared = categories_df.copy()
    prepared.columns = [str(col).strip() for col in prepared.columns]
    prepared = _normalise_product_columns(_rename_product_level_columns(prepared))
    column = find_client_block_category_column(prepared)
    if column is None or any(name not in prepared.columns for name in PRODUCT_COLUMNS):
        return empty

    cleaned = _column_series(prepared, column).map(_category_cell_text)
    filled = prepared.loc[cleaned.ne("")].copy()
    if filled.empty:
        return empty
    filled[CLIENT_BLOCK_CATEGORY_COLUMN] = cleaned.loc[filled.index].to_numpy()
    return filled[columns].drop_duplicates(subset=PRODUCT_COLUMNS, keep="first")


def _category_cell_text(value: object) -> str:
    """Текст ячейки категории. Пустые и служебные значения — пустая строка."""
    if value is None or (isinstance(value, float) and pd.isna(value)):
        return ""
    text = str(value).strip()
    if not text or text.casefold() in {"nan", "none", "<na>"}:
        return ""
    return text


def _month_label(value: object) -> str:
    """Месяц как в файле. Дата Excel показывается как ММ.ГГГГ."""
    if value is None or (isinstance(value, float) and pd.isna(value)):
        return ""
    if isinstance(value, (pd.Timestamp, datetime)):
        if pd.isna(value):
            return ""
        return value.strftime("%m.%Y")
    text = str(value).strip()
    if not text or text.casefold() in {"nan", "nat", "none", "<na>"}:
        return ""
    if text.endswith("00:00:00"):
        parsed = pd.to_datetime(text, errors="coerce")
        if pd.notna(parsed):
            return parsed.strftime("%m.%Y")
    return text


def _month_sort_value(label: object) -> str:
    """Ключ сортировки из текста, без сравнения дат и строк между собой."""
    text = "" if label is None else str(label).strip()
    try:
        parsed = pd.to_datetime(text, format="%m.%Y", errors="coerce")
    except (TypeError, ValueError):
        return f"1|{text}"
    if isinstance(parsed, pd.Series) or pd.isna(parsed):
        return f"1|{text}"
    return f"0|{pd.Timestamp(parsed).strftime('%Y-%m')}"
