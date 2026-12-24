import os
import re
import uuid
import xml.etree.ElementTree as ET
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import List, Optional

from google import genai
from google.genai import types
from pydantic import BaseModel, Field, field_validator


def _parse_decimal_safe(v) -> Decimal:
    """Безопасно превращает пустую строку, прочерк или число с запятой в Decimal."""
    if v is None:
        return Decimal("0")
    if isinstance(v, Decimal):
        return v
    if isinstance(v, (int, float)):
        return Decimal(str(v))
    s = str(v).strip().replace("\u00a0", "").replace(" ", "").replace(",", ".")
    if not s or s in ("-", "—", "–", "null", "None"):
        return Decimal("0")
    try:
        return Decimal(s)
    except InvalidOperation:
        return Decimal("0")


class Party(BaseModel):
    name: str = Field(default="", description="Наименование организации или ФИО ИП")
    inn: str = Field(default="", description="ИНН")
    kpp: Optional[str] = Field(default="", description="КПП (для ИП пусто)")


class DocumentItem(BaseModel):
    row_number: int = Field(default=1, description="Номер строки")
    name: str = Field(default="", description="Наименование товара/услуги")
    unit_name: str = Field(default="шт", description="Единица измерения")
    okei_code: str = Field(default="796", description="Код ОКЕИ (например, 796 для шт, 166 для кг, 839 для компл)")
    quantity: Decimal = Field(default=Decimal("0"), description="Количество (если не указано, пиши 0)")
    price: Decimal = Field(default=Decimal("0"), description="Цена без НДС (если не указана, пиши 0)")
    amount_without_vat: Decimal = Field(default=Decimal("0"), description="Сумма без НДС")
    vat_rate: str = Field(
        default="22%",
        description="Ставка НДС точно как в документе: 22%, 20%, 10%, 5%, 7%, 0% или без НДС",
    )
    vat_amount: Decimal = Field(default=Decimal("0"), description="Сумма НДС")
    amount_with_vat: Decimal = Field(default=Decimal("0"), description="Сумма с НДС")

    @field_validator(
        "quantity",
        "price",
        "amount_without_vat",
        "vat_amount",
        "amount_with_vat",
        mode="before",
    )
    @classmethod
    def clean_decimal_fields(cls, v):
        return _parse_decimal_safe(v)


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

    @field_validator("total_without_vat", "total_vat", "total_with_vat", mode="before")
    @classmethod
    def clean_total_fields(cls, v):
        return _parse_decimal_safe(v)


class PrimaryDocumentList(BaseModel):
    documents: List[PrimaryDocument]


def _to_dec(val) -> Decimal:
    return _parse_decimal_safe(val).quantize(Decimal("0.01"))


def validate_math(doc: PrimaryDocument) -> None:
    """Проверяет арифметику по строкам и итогам, записывает расхождения в math_warnings."""
    warnings = []
    sum_no_vat = Decimal("0.00")
    sum_vat = Decimal("0.00")
    sum_with_vat = Decimal("0.00")

    for item in doc.items:
        if item.quantity > 0 and item.price > 0:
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
        "Если количество или цена не указаны (пустая ячейка или прочерк), передавай 0, а не пустую строку. "
        "Дату приводи к формату DD.MM.YYYY. Поле function: СЧФДОП (для УПД со статусом 1), "
        "ДОП (для УПД со статусом 2 / накладной / акта), СЧФ (для счёта-фактуры). "
        "Ставку НДС бери СТРОГО из документа (например: 22%, 20%, 10%, 5%, 7%, 0%, без НДС). "
        "Не меняй 22% на 20%! Поле math_warnings оставь пустым."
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
        attrs = {"НаимОрг": party.name or "Без названия", "ИННЮЛ": inn_clean}
        kpp_clean = re.sub(r"\D", "", party.kpp or "")
        if kpp_clean:
            attrs["КПП"] = kpp_clean
        ET.SubElement(sv, "СвЮЛУч", **attrs)


def build_upd_xml(doc: PrimaryDocument, output_dir: str = ".") -> str:
    """Формирует XML-файл УПД в формате ФНС 5.03 (кодировка windows-1251) для загрузки в 1С."""
    now = datetime.now()
    date_str = now.strftime("%Y%m%d")
    time_str = now.strftime("%H.%M.%S")
    file_id = f"ON_NSCHFDOPPR_2_{uuid.uuid4().hex[:12]}_{date_str}_{uuid.uuid4().hex[:8]}"

    root = ET.Element("Файл", ИдФайл=file_id, ВерсФорм="5.03", ВерсПрог="ScanTo1C")

    doc_date = doc.doc_date or now.strftime("%d.%m.%Y")
    doc_num = (doc.doc_number or "1").strip()
    func = doc.function if doc.function in ("СЧФДОП", "ДОП", "СЧФ") else "СЧФДОП"

    dok = ET.SubElement(
        root,
        "Документ",
        КНД="1115131",
        Функция=func,
        ВремИнфПр=time_str,
        ДатаИнфПр=now.strftime("%d.%m.%Y"),
    )

    sv_sf = ET.SubElement(dok, "СвСчФакт", НомерДок=doc_num, ДатаДок=doc_date)
    _party_element(sv_sf, "СвПрод", doc.seller)
    _party_element(sv_sf, "СвПокуп", doc.buyer)
    ET.SubElement(sv_sf, "ДенИзм", КодОКВ="643", НаимОКВ="Российский рубль")

    tab = ET.SubElement(dok, "ТаблСчФакт")
    total_no_vat = Decimal("0.00")
    total_vat = Decimal("0.00")
    total_with_vat = Decimal("0.00")

    for item in doc.items:
        no_vat = _to_dec(item.amount_without_vat)
        vat = _to_dec(item.vat_amount)
        with_vat = _to_dec(item.amount_with_vat)
        total_no_vat += no_vat
        total_vat += vat
        total_with_vat += with_vat

        vat_rate = (item.vat_rate or "22%").strip()
        row = ET.SubElement(
            tab,
            "СведТов",
            НомСтр=str(item.row_number),
            НаимТов=item.name or "Товар/услуга",
            ОКЕИ_Тов=str(item.okei_code or "796"),
            НаимЕдИзм=item.unit_name or "шт",
            КолТов=f"{_parse_decimal_safe(item.quantity):.3f}",
            ЦенаТов=f"{_to_dec(item.price):.2f}",
            СтТовБезНДС=f"{no_vat:.2f}",
            НалСт=vat_rate,
            СтТовУчНал=f"{with_vat:.2f}",
        )
        ET.SubElement(row, "Акциз").append(ET.Element("БезАкциз"))
        nal_el = ET.SubElement(row, "СумНал")
        if "без" in vat_rate.lower():
            b_el = ET.SubElement(nal_el, "БезНДС")
            b_el.text = "без НДС"
        else:
            s_el = ET.SubElement(nal_el, "СумНал")
            s_el.text = f"{vat:.2f}"

    vsego = ET.SubElement(
        tab,
        "ВсегоОпл",
        СтТовБезНДСВсего=f"{total_no_vat:.2f}",
        СтТовУчНалВсего=f"{total_with_vat:.2f}",
    )
    sum_nal_vsego = ET.SubElement(vsego, "СумНалВсего")
    sn = ET.SubElement(sum_nal_vsego, "СумНал")
    sn.text = f"{total_vat:.2f}"

    safe_num = re.sub(r"[^\w\-]", "_", doc_num)
    filename = f"UPD_{safe_num}_{doc_date.replace('.', '-')}.xml"
    os.makedirs(output_dir, exist_ok=True)
    out_path = os.path.join(output_dir, filename)

    xml_bytes = ET.tostring(root, encoding="windows-1251", xml_declaration=True)
    with open(out_path, "wb") as f:
        f.write(xml_bytes)

    return out_path
