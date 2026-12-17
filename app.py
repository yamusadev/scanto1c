import os
import tempfile
from decimal import Decimal

import pandas as pd
import streamlit as st

from main import DocumentItem, PrimaryDocument, build_upd_xml, recognize_documents

st.set_page_config(page_title="Скан → XML для 1С", layout="wide")

# --- 1. Проверка пароля для входа ---
app_password = None
try:
    app_password = st.secrets.get("APP_PASSWORD")
except Exception:
    pass
if not app_password:
    app_password = os.environ.get("APP_PASSWORD")

if app_password:
    if not st.session_state.get("authenticated", False):
        st.title("Вход в сервис")
        pwd = st.text_input("Введите пароль:", type="password")
        if st.button("Войти", type="primary"):
            if pwd == app_password:
                st.session_state["authenticated"] = True
                st.rerun()
            else:
                st.error("Неверный пароль")
        st.stop()

# Инициализируем счётчик для сброса загрузчика файлов
if "uploader_key" not in st.session_state:
    st.session_state["uploader_key"] = 0

# --- 2. Основной интерфейс сервиса ---
st.title("Распознавание документов в XML (формат ФНС 5.03)")

# Подхватываем API-ключ из Secrets (в облаке) или из переменных окружения (локально)
default_key = ""
try:
    default_key = st.secrets.get("GEMINI_API_KEY", "")
except Exception:
    pass
if not default_key:
    default_key = os.environ.get("GEMINI_API_KEY", "")

api_key = st.sidebar.text_input(
    "GEMINI_API_KEY",
    value=default_key,
    type="password",
    help="Ключ из Google AI Studio",
)
if api_key:
    os.environ["GEMINI_API_KEY"] = api_key

if app_password and st.sidebar.button("Выйти"):
    st.session_state["authenticated"] = False
    st.rerun()

uploaded_files = st.file_uploader(
    "Перетащите один PDF (в т.ч. многостраничный) или несколько фото одного документа (JPG, PNG)",
    type=["pdf", "jpg", "jpeg", "png"],
    accept_multiple_files=True,
    key=f"uploader_{st.session_state['uploader_key']}",
)

# Кнопки управления рядом
btn_col1, btn_col2, _ = st.columns([2, 2, 6])
with btn_col1:
    recognize_clicked = st.button(
        "Распознать документ",
        type="primary",
        disabled=not uploaded_files,
        use_container_width=True,
    )
with btn_col2:
    clear_clicked = st.button(
        "Очистить",
        disabled=(not uploaded_files and "doc" not in st.session_state),
        use_container_width=True,
    )

if clear_clicked:
    st.session_state.pop("doc", None)
    st.session_state["uploader_key"] += 1
    st.rerun()

if recognize_clicked and uploaded_files:
    if not os.environ.get("GEMINI_API_KEY"):
        st.warning("Введите GEMINI_API_KEY в левой панели.")
        st.stop()

    with st.spinner(f"Распознаю {len(uploaded_files)} файл(ов) через Gemini..."):
        temp_paths = []
        try:
            for uf in uploaded_files:
                suffix = os.path.splitext(uf.name)[1]
                with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as tmp:
                    tmp.write(uf.read())
                    temp_paths.append(tmp.name)

            doc = recognize_documents(temp_paths)
            st.session_state["doc"] = doc
        except Exception as e:
            st.error(f"Ошибка при распознавании: {e}")
        finally:
            for p in temp_paths:
                if os.path.exists(p):
                    os.remove(p)

# Отображение и редактирование результата
if "doc" in st.session_state:
    doc: PrimaryDocument = st.session_state["doc"]

    if doc.math_warnings:
        st.error("Обнаружены расхождения в математике — проверьте выделенные позиции:")
        for w in doc.math_warnings:
            st.write(f"- {w}")
    else:
        st.success("Математика сошлась без ошибок.")

    st.subheader("Реквизиты документа")
    col1, col2, col3 = st.columns(3)
    with col1:
        doc.function = st.selectbox(
            "Функция", ["СЧФДОП", "ДОП", "СЧФ"], index=["СЧФДОП", "ДОП", "СЧФ"].index(doc.function)
        )
    with col2:
        doc.doc_number = st.text_input("Номер документа", doc.doc_number)
    with col3:
        doc.doc_date = st.text_input("Дата документа (DD.MM.YYYY)", doc.doc_date)

    c_seller, c_buyer = st.columns(2)
    with c_seller:
        st.markdown("**Продавец**")
        doc.seller.name = st.text_input("Наименование продавца", doc.seller.name)
        doc.seller.inn = st.text_input("ИНН продавца", doc.seller.inn)
        doc.seller.kpp = st.text_input("КПП продавца", doc.seller.kpp or "")
    with c_buyer:
        st.markdown("**Покупатель**")
        doc.buyer.name = st.text_input("Наименование покупателя", doc.buyer.name)
        doc.buyer.inn = st.text_input("ИНН покупателя", doc.buyer.inn)
        doc.buyer.kpp = st.text_input("КПП покупателя", doc.buyer.kpp or "")

    st.subheader("Табличная часть (можно редактировать ячейки)")
    items_data = [
        {
            "№": item.row_number,
            "Наименование": item.name,
            "Ед. изм.": item.unit_name,
            "ОКЕИ": item.okei_code,
            "Кол-во": float(item.quantity),
            "Цена": float(item.price),
            "Сумма без НДС": float(item.amount_without_vat),
            "Ставка НДС": item.vat_rate,
            "НДС": float(item.vat_amount),
            "Сумма с НДС": float(item.amount_with_vat),
        }
        for item in doc.items
    ]
    edited_df = st.data_editor(pd.DataFrame(items_data), num_rows="dynamic", use_container_width=True)

    if st.button("Сформировать XML"):
        new_items = []
        for idx, row in edited_df.iterrows():
            new_items.append(
                DocumentItem(
                    row_number=int(row["№"]),
                    name=str(row["Наименование"]),
                    unit_name=str(row["Ед. изм."]),
                    okei_code=str(row["ОКЕИ"]),
                    quantity=Decimal(str(row["Кол-во"])),
                    price=Decimal(str(row["Цена"])),
                    amount_without_vat=Decimal(str(row["Сумма без НДС"])),
                    vat_rate=str(row["Ставка НДС"]),
                    vat_amount=Decimal(str(row["НДС"])),
                    amount_with_vat=Decimal(str(row["Сумма с НДС"])),
                )
            )
        doc.items = new_items
        doc.total_without_vat = sum((i.amount_without_vat for i in new_items), Decimal("0.00"))
        doc.total_vat = sum((i.vat_amount for i in new_items), Decimal("0.00"))
        doc.total_with_vat = sum((i.amount_with_vat for i in new_items), Decimal("0.00"))

        xml_path = build_upd_xml(doc, output_dir=tempfile.gettempdir())
        with open(xml_path, "rb") as f:
            xml_bytes = f.read()

        st.download_button(
            label="Скачать XML для 1С",
            data=xml_bytes,
            file_name=os.path.basename(xml_path),
            mime="application/xml",
        )
