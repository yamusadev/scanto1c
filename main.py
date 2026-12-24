import os
import re
import uuid
import xml.etree.ElementTree as ET
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import List, Optional

from google import genai
from google.genai import types
from pydantic import BaseModel, Field


class Party(BaseModel):
    name: str = Field(default="", description="Наименование организации или ФИО ИП")
    inn: str = Field(default="", description="ИНН")
    kpp: Optional[str] = Field(default="", description="КПП (для ИП пусто)")


class DocumentItem(BaseModel):
    row_number: int = Field(default=1, description="Номер строки")
    name: str = Field(default="", description="Наименование товара/услуги")
    unit_name: str = Field(default="шт", description="Единица измерения")
    okei_code: str = Field(default="796", description="Код ОКЕИ (например, 796 для шт, 166 для кг, 839 для компл)")
    quantity: Decimal = Field(default=Decimal("0"), description="Количество")
    price: Decimal = Field(default=Decimal("0"), description="Цена без НДС")
    amount_without_vat: Decimal = Field(default=Decimal("0"), description="Сумма без НДС")
    vat_rate: str = Field(default="20%", description="Ставка НДС: 20%, 10%, 5%, 7%, 0% или без НДС")
    vat_amount: Decimal = Field(default=Decimal("0"), description="Сумма НДС")
    amount_with_vat: Decimal = Field(default=Decimal("0"), description="Сумма с НДС")


class PrimaryDocument(BaseModel):
    function: str = Field(default="СЧФДОП", description="Функция документа: СЧФДОП, ДОП или СЧФ")
    doc_number: str = Field(default="", description="Номер документа")
    doc_date: str = Field(default="", description="Дата документа в формате DD.MM.YYYY")
    seller: Party = Field(default_factory=Party, description="Продавец")
    buyer: Party = Field(default_factory=Party, description="Покупатель")
    items: List[DocumentItem] = Field(default_factory=list, description="Табличная часть")
    total_without_vat: Decimal = Field(default=Decimal("0.00"), description="Итого без НДС")
    total_vat: Decimal = Field(default=Decimal("0.00"), description="Итого НДС")
    total_with_vat: Decimal = Field(default=Decimal("0.00"), description="Итого с НДС")
    math_warnings: List[str] = Field(default_factory=list, description="Предупреждения о расхождениях")


class PrimaryDocumentList(BaseModel):
    documents: List[PrimaryDocument]


def _to_dec(val) -> Decimal:
    try:
        return Decimal(str(val).replace(",", ".").replace(" ", "")).quantize(Decimal("0.01"))
    except (InvalidOperation, ValueError):
        return Decimal("0.00")


def validate_math(doc: PrimaryDocument) -> None:
    """Проверяет арифметику по строкам и итогам, записывает расхождения в math_warnings."""
    warnings = []
    sum_no_vat = Decimal("0.00")
    sum_vat = Decimal("0.00")
    sum_with_vat = Decimal("0.00")

    for item in doc.items:
        calc_no_vat = (item.quantity * item.price).quantize(Decimal("0.01"))
        if abs(calc_no_vat - item.amount_without_vat) > Decimal("0.05"):
            warnings.append(
                f"Строка {item.row_number} ({item.name}): "
                f"{item.quantity} × {item.price} = {calc_no_vat}, а в документе указано {item.amount_without_vat}"
            )
        calc_with_vat = (item.amount_without_vat + item.vat_amount).quantize(Decimal("0.01"))
        if abs(calc_with_vat - item.amount_with_vat) > Decimal("0.05"):
            warnings.append(
                f"Строка {item.row_number} ({item.name}): "
                f"{item.amount_without_vat} + НДС {item.vat_amount} = {calc_with_vat}, а указано {item.amount_with_vat}"
            )
        sum_no_vat += item.amount_without_vat
        sum_vat += item.vat_amount
        sum_with_vat += item.amount_with_vat

    if doc.total_with_vat > 0 and abs(sum_with_vat - doc.total_with_vat) > Decimal("0.05"):
        warnings.append(
            f"Итого с НДС: сумма строк = {sum_with_vat}, а в итоге документа указано {doc.total_with_vat}"
        )

    doc.total_without_vat = sum_no_vat
    doc.total_vat = sum_vat
    doc.total_with_vat = sum_with_vat
    doc.math_warnings = warnings


def recognize_multiple_documents(file_paths: List[str]) -> List[PrimaryDocument]:
    """
    Распознаёт ОДИН или НЕСКОЛЬКО первичных документов (УПД, СЧФ, ДОП),
    даже если они находятся в одном многостраничном PDF или на нескольких фото.
    """
    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key:
        raise ValueError("Не задан GEMINI_API_KEY")

    client = genai.Client(api_key=api_key)

    contents = []
    for path in file_paths:
        ext = os.path.splitext(path)[1].lower()
        if ext == ".pdf":
            mime_type = "application/pdf"
        elif ext in (".jpg", ".jpeg"):
            mime_type = "image/jpeg"
        elif ext == ".png":
            mime_type = "image/png"
        else:
            mime_type = "application/octet-stream"

        with open(path, "rb") as f:
            file_bytes = f.read()

        contents.append(types.Part.from_bytes(data=file_bytes, mime_type=mime_type))

    prompt = (
        "Ты — профессиональный российский бухгалтер. Проанализируй переданные файлы/страницы. "
        "В одном файле (или наборе фото) может быть КАК ОДИН документ, ТАК И НЕСКОЛЬКО "
        "разных первичных документов (УПД, Счёт-фактура, ТОРГ-12, акт). "
        "Разделяй их на отдельные документы по смене номера, даты, шапки, продавца или покупателя. "
        "Если один документ занимает несколько страниц (например, продолжение таблицы на стр. 2), "
        "ОБЯЗАТЕЛЬНО объедини их в один объект документа. "
        "Для каждого документа извлеки реквизиты, табличную часть и суммы. "
        "Дату приводи к формату DD.MM.YYYY. Поле function: СЧФДОП (для УПД со статусом 1), "
        "ДОП (для УПД со статусом 2 / накладной / акта), СЧФ (для счёта-фактуры). "
        "Ставку НДС пиши как 20%, 10%, 5%, 7%, 0% или без НДС. Поле math_warnings оставь пустым."
    )
    contents.append(prompt)

    response = client.models.generate_content(
        model="gemini-3.5-flash-lite",
        contents=contents,
        config=types.GenerateContentConfig(
            response_mime_type="application/json",
            response_schema=PrimaryDocumentList,
            temperature=0.0,
        ),
    )

    result = PrimaryDocumentList.model_validate_json(response.text)
    for doc in result.documents:
        validate_math(doc)
    return result.documents


def recognize_documents(file_paths: List[str]) -> PrimaryDocument:
    """Обёртка для обратной совместимости (возвращает первый найденный документ)."""
    docs = recognize_multiple_documents(file_paths)
    if not docs:
        raise ValueError("Не удалось распознать ни одного документа.")
    return docs[0]


def _party_element(parent: ET.Element, tag: str, party: Party) -> None:
    el = ET.SubElement(parent, tag)
    sv = ET.SubElement(el, "ИдСв")
    inn_clean = re.sub(r"\D", "", party.inn or "")
    if len(inn_clean) == 12:
        ET.SubElement(sv, "СвИП", ИННФЛ=inn_clean)
    else:
