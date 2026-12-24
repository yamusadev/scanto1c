import mimetypes
import os
import sys
import uuid
import xml.etree.ElementTree as ET
from datetime import datetime
from decimal import Decimal
from typing import Literal, Optional

from google import genai
from google.genai import types
from pydantic import BaseModel, Field, model_validator


# --- 1. Схема данных для LLM (с проверкой математики) ---


class Counterparty(BaseModel):
    name: str = Field(description="Наименование организации или ФИО для ИП")
    inn: str = Field(description="ИНН (10 цифр для ЮЛ, 12 для ИП)")
    kpp: Optional[str] = Field(None, description="КПП (9 цифр, для ИП отсутствует)")
    address: Optional[str] = Field(None, description="Адрес контрагента")


class DocumentItem(BaseModel):
    row_number: int = Field(description="Номер строки по порядку")
    name: str = Field(description="Наименование товара, работы или услуги")
    okei_code: Optional[str] = Field("796", description="Код ОКЕИ (796 для шт, 166 для кг, 362 для усл)")
    unit_name: Optional[str] = Field("шт", description="Единица измерения (шт, кг, усл)")
    quantity: Decimal = Field(description="Количество")
    price: Decimal = Field(description="Цена за единицу без НДС")
    amount_without_vat: Decimal = Field(description="Сумма без НДС")
    vat_rate: Literal["без НДС", "0%", "5%", "7%", "10%", "20%", "22%", "20/120", "10/110", "22/122"] = Field(
        description="Ставка НДС"
    )
    vat_amount: Decimal = Field(default=Decimal("0.00"), description="Сумма НДС (0.00 если без НДС)")
    amount_with_vat: Decimal = Field(description="Сумма с НДС")

    row_warnings: list[str] = Field(default_factory=list, exclude=True)

    @model_validator(mode="after")
    def validate_row_math(self) -> "DocumentItem":
        tolerance = Decimal("0.02")

        expected_no_vat = (self.quantity * self.price).quantize(Decimal("0.01"))
        if abs(expected_no_vat - self.amount_without_vat) > tolerance:
            self.row_warnings.append(
                f"Строка {self.row_number}: {self.quantity} * {self.price} = {expected_no_vat}, "
                f"а в документе без НДС {self.amount_without_vat}"
            )

        expected_with_vat = self.amount_without_vat + self.vat_amount
        if abs(expected_with_vat - self.amount_with_vat) > tolerance:
            self.row_warnings.append(
                f"Строка {self.row_number}: {self.amount_without_vat} + НДС {self.vat_amount} = {expected_with_vat}, "
                f"а с НДС указано {self.amount_with_vat}"
            )
        return self


class PrimaryDocument(BaseModel):
    function: Literal["СЧФДОП", "ДОП", "СЧФ"] = Field(
        default="СЧФДОП",
        description="СЧФДОП для УПД со статусом 1, ДОП для УПД со статусом 2 / накладной без НДС, СЧФ для счета-фактуры",
    )
    doc_number: str = Field(description="Номер документа")
    doc_date: str = Field(description="Дата документа строго в формате DD.MM.YYYY")
    seller: Counterparty = Field(description="Продавец / Поставщик")
    buyer: Counterparty = Field(description="Покупатель / Заказчик")
    items: list[DocumentItem] = Field(description="Табличная часть")
    total_without_vat: Decimal = Field(description="Итого без НДС")
    total_vat: Decimal = Field(default=Decimal("0.00"), description="Итого НДС")
    total_with_vat: Decimal = Field(description="Итого с НДС")

    math_warnings: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_totals(self) -> "PrimaryDocument":
        tolerance = Decimal("0.05")
        for item in self.items:
            self.math_warnings.extend(item.row_warnings)

        sum_no_vat = sum((i.amount_without_vat for i in self.items), Decimal("0.00"))
        sum_vat = sum((i.vat_amount for i in self.items), Decimal("0.00"))
        sum_with_vat = sum((i.amount_with_vat for i in self.items), Decimal("0.00"))

        if abs(sum_no_vat - self.total_without_vat) > tolerance:
            self.math_warnings.append(f"Итого без НДС: сумма строк {sum_no_vat} != {self.total_without_vat}")
        if abs(sum_vat - self.total_vat) > tolerance:
            self.math_warnings.append(f"Итого НДС: сумма строк {sum_vat} != {self.total_vat}")
        if abs(sum_with_vat - self.total_with_vat) > tolerance:
            self.math_warnings.append(f"Итого с НДС: сумма строк {sum_with_vat} != {self.total_with_vat}")
        return self


# --- 2. Распознавание одного или нескольких файлов через Gemini API ---


SYSTEM_PROMPT = """
Ты — эксперт по бухгалтерским документам РФ.
Извлеки данные из прикрепленного первичного документа (УПД, счет-фактура, ТОРГ-12, акт) в заданную JSON-схему.

Правила:
1. Документ может состоять из нескольких страниц или нескольких файлов. Обязательно просмотри ВСЕ страницы до самого конца, объедини табличную часть в единый сквозной список (сохраняя нумерацию строк) и бери итоговые суммы с последней страницы.
2. Дату возвращай строго в формате DD.MM.YYYY.
3. Числа без пробелов, разделитель дробной части — точка.
4. Если НДС отсутствует или прочерк, указывай vat_rate = 'без НДС' и vat_amount = 0.00.
5. Особое внимание обращай на цифры под синей печатью или подписью.
"""


def recognize_documents(file_paths: list[str]) -> PrimaryDocument:
    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key:
        raise ValueError("Не задана переменная окружения GEMINI_API_KEY")

    client = genai.Client(api_key=api_key)

    contents = []
    for path in file_paths:
        mime_type, _ = mimetypes.guess_type(path)
        if not mime_type:
            mime_type = "application/pdf" if path.lower().endswith(".pdf") else "image/jpeg"
        with open(path, "rb") as f:
            contents.append(types.Part.from_bytes(data=f.read(), mime_type=mime_type))

    contents.append(
        "Это страницы одного первичного документа. "
        "Обязательно просмотри ВСЕ страницы до конца, объедини табличную часть в единый список "
        "и извлеки итоговые суммы с последней страницы."
    )

    response = client.models.generate_content(
        model="gemini-3.5-flash-lite",
        contents=contents,
        config=types.GenerateContentConfig(
            system_instruction=SYSTEM_PROMPT,
            response_mime_type="application/json",
            response_schema=PrimaryDocument,
            temperature=0.0,
        ),
    )
    return response.parsed


# --- 3. Сборка XML формата ФНС 5.03 для 1С ---


def add_party_id(parent: ET.Element, party: Counterparty):
    id_sv = ET.SubElement(parent, "ИдСв")
    if len(party.inn) == 10:
        attrs = {"НаимОрг": party.name, "ИННЮЛ": party.inn}
        if party.kpp:
            attrs["КПП"] = party.kpp
        ET.SubElement(id_sv, "СвЮЛУч", attrs)
    else:
        parts = party.name.replace("ИП ", "").strip().split()
        surname = parts[0] if len(parts) > 0 else "НеУказано"
        first_name = parts[1] if len(parts) > 1 else "НеУказано"
        patronymic = parts[2] if len(parts) > 2 else ""
        sv_ip = ET.SubElement(id_sv, "СвИП", {"ИННФЛ": party.inn})
        fio_attrs = {"Фамилия": surname, "Имя": first_name}
        if patronymic:
            fio_attrs["Отчество"] = patronymic
        ET.SubElement(sv_ip, "ФИО", fio_attrs)


def build_upd_xml(doc: PrimaryDocument, output_dir: str = ".") -> str:
    now = datetime.now()
    date_file = now.strftime("%Y%m%d")
    date_str = now.strftime("%d.%m.%Y")
    time_str = now.strftime("%H.%M.%S")

    buyer_id = f"2BM-{doc.buyer.inn}-{doc.buyer.kpp or ''}"
    seller_id = f"2BM-{doc.seller.inn}-{doc.seller.kpp or ''}"
    file_id = f"ON_NSCHFDOPPR_{buyer_id}_{seller_id}_{date_file}_{uuid.uuid4()}_0_0_0_0_0_00"

    root = ET.Element(
        "Файл",
        {"ИдФайл": file_id, "ВерсФорм": "5.03", "ВерсПрог": "Doc2XML_1C 1.0"},
    )

    doc_elem = ET.SubElement(
        root,
        "Документ",
        {
            "КНД": "1115131",
            "Функция": doc.function,
            "ПоФактХЖ": "Документ об отгрузке товаров (выполнении работ), передаче имущественных прав (документ об оказании услуг)",
            "НаимДокОпр": "Универсальный передаточный документ",
            "ДатаИнфПр": date_str,
            "ВремИнфПр": time_str,
            "НаимЭконСубСост": doc.seller.name,
        },
    )

    sv_sf = ET.SubElement(doc_elem, "СвСчФакт", {"НомерДок": doc.doc_number, "ДатаДок": doc.doc_date})

    sv_prod = ET.SubElement(sv_sf, "СвПрод")
    add_party_id(sv_prod, doc.seller)
    addr_prod = ET.SubElement(sv_prod, "Адрес")
    ET.SubElement(
        addr_prod, "АдрИнф", {"КодСтр": "643", "НаимСтран": "Россия", "АдрТекст": doc.seller.address or "Россия"}
    )

    gruz_ot = ET.SubElement(sv_sf, "ГрузОт")
    ET.SubElement(gruz_ot, "ОнЖе").text = "он же"

    ET.SubElement(
        sv_sf,
        "ДокПодтвОтгрНом",
        {"РеквНаимДок": "Универсальный передаточный документ", "РеквНомерДок": doc.doc_number, "РеквДатаДок": doc.doc_date},
    )

    sv_pokup = ET.SubElement(sv_sf, "СвПокуп")
    add_party_id(sv_pokup, doc.buyer)
    addr_pokup = ET.SubElement(sv_pokup, "Адрес")
    ET.SubElement(
        addr_pokup, "АдрИнф", {"КодСтр": "643", "НаимСтран": "Россия", "АдрТекст": doc.buyer.address or "Россия"}
    )

    ET.SubElement(sv_sf, "ДенИзм", {"КодОКВ": "643", "НаимОКВ": "Российский рубль"})

    tbl = ET.SubElement(doc_elem, "ТаблСчФакт")
    has_vat = False

    for idx, item in enumerate(doc.items, start=1):
        sved_tov = ET.SubElement(
            tbl,
            "СведТов",
            {
                "НомСтр": str(idx),
                "НаимТов": item.name,
                "ОКЕИ_Тов": item.okei_code or "796",
                "НаимЕдИзм": item.unit_name or "шт",
                "КолТов": f"{item.quantity:.2f}",
                "ЦенаТов": f"{item.price:.2f}",
                "СтТовБезНДС": f"{item.amount_without_vat:.2f}",
                "НалСт": item.vat_rate,
                "СтТовУчНал": f"{item.amount_with_vat:.2f}",
            },
        )
        akciz = ET.SubElement(sved_tov, "Акциз")
        ET.SubElement(akciz, "БезАкциз").text = "без акциза"

        sum_nal = ET.SubElement(sved_tov, "СумНал")
        if item.vat_rate.lower() == "без ндс":
            ET.SubElement(sum_nal, "БезНДС").text = "без НДС"
        else:
            has_vat = True
            ET.SubElement(sum_nal, "СумНал").text = f"{item.vat_amount:.2f}"

    vsego = ET.SubElement(
        tbl,
        "ВсегоОпл",
        {
            "СтТовБезНДСВсего": f"{doc.total_without_vat:.2f}",
            "СтТовУчНалВсего": f"{doc.total_with_vat:.2f}",
        },
    )
    sum_nal_vsego = ET.SubElement(vsego, "СумНалВсего")
    if has_vat:
        ET.SubElement(sum_nal_vsego, "СумНал").text = f"{doc.total_vat:.2f}"
    else:
        ET.SubElement(sum_nal_vsego, "БезНДС").text = "без НДС"

    sv_prod_per = ET.SubElement(doc_elem, "СвПродПер")
    ET.SubElement(
        sv_prod_per,
        "СвПер",
        {"СодОпер": "Товары переданы, работы сданы, услуги оказаны", "ДатаПер": doc.doc_date},
    )

    podp = ET.SubElement(doc_elem, "Подписант", {"Должн": "Руководитель", "ТипПодпис": "1", "СпосПодтПолном": "1"})
    ET.SubElement(podp, "ФИО", {"Фамилия": "НеУказан", "Имя": "НеУказан"})

    ET.indent(root, space="  ", level=0)
    output_path = os.path.join(output_dir, f"{file_id}.xml")
    xml_bytes = ET.tostring(root, encoding="windows-1251", xml_declaration=True)
    with open(output_path, "wb") as f:
        f.write(xml_bytes)

    return output_path


# --- 4. Запуск из консоли (поддерживает 1 или несколько файлов) ---


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print("Использование: python main.py <файл1.pdf> [файл2.jpg ...]")
        sys.exit(1)

    scan_paths = sys.argv[1:]
    print(f"Распознаю файлы: {', '.join(scan_paths)} ...")
    document = recognize_documents(scan_paths)

    print(f"\nНайдено: {document.function} № {document.doc_number} от {document.doc_date}")
    print(f"Продавец: {document.seller.name} (ИНН {document.seller.inn})")
    print(f"Покупатель: {document.buyer.name} (ИНН {document.buyer.inn})")
    print(f"Позиций: {len(document.items)}, Итого с НДС: {document.total_with_vat}")

    if document.math_warnings:
        print("\nВНИМАНИЕ — найдены расхождения в математике:")
        for w in document.math_warnings:
            print(f"  - {w}")
    else:
        print("\nМатематика сошлась без ошибок.")

    out_xml = build_upd_xml(document)
    print(f"\nГотово! XML сохранен: {out_xml}")
    from typing import List
from pydantic import BaseModel
from google import genai
from google.genai import types
import os


class PrimaryDocumentList(BaseModel):
    documents: List[PrimaryDocument]


def recognize_multiple_documents(file_paths: List[str]) -> List[PrimaryDocument]:
    """
    Распознаёт ОДИН или НЕСКОЛЬКО первичных документов (УПД, СЧФ, ДОП),
    даже если они находятся в одном многостраничном PDF или вперемешку на фото.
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
        "Ты — профессиональный бухгалтер. Проанализируй переданные файлы/страницы. "
        "В одном файле (или наборе фото) может быть КАК ОДИН документ, ТАК И НЕСКОЛЬКО "
        "разных первичных документов (УПД, Счёт-фактура, ТОРГ-12). "
        "Разделяй их на отдельные документы по смене номера, даты, шапки, продавца или покупателя. "
        "Для каждого найденного документа извлеки все реквизиты, табличную часть и суммы. "
        "Если один документ занимает несколько страниц (например, продолжение таблицы на стр. 2), "
        "ОБЯЗАТЕЛЬНО объедини их в один объект документа."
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
    return result.documents
