import base64
import email
import imaplib
import io
import os
import re
import tempfile
import zipfile
from decimal import Decimal
from email.header import decode_header

import pandas as pd
import streamlit as st

from main import (
    DocumentItem,
    PrimaryDocument,
    build_upd_xml,
    recognize_multiple_documents,
)

st.set_page_config(page_title="Скан → XML для 1С", layout="wide")


# --- Вспомогательные функции ---
def get_secret(key: str, default: str = "") -> str:
    try:
        val = st.secrets.get(key)
        if val is not None:
            return str(val)
    except Exception:
        pass
    return os.environ.get(key, default)


def decode_mime_str(value: str) -> str:
    if not value:
        return ""
    parts = decode_header(value)
    result = []
    for text, enc in parts:
        if isinstance(text, bytes):
            result.append(text.decode(enc or "utf-8", errors="replace"))
        else:
            result.append(str(text))
    return "".join(result)


def decode_imap_utf7(s: str) -> str:
    """Декодирует названия папок Mail.ru из IMAP modified UTF-7 в читаемый русский текст."""
    def _decode_match(m):
        encoded = m.group(1)
        if not encoded:
            return "&"
        b64 = encoded.replace(",", "/")
        b64 += "=" * ((4 - len(b64) % 4) % 4)
        return base64.b64decode(b64).decode("utf-16-be")

    return re.sub(r"&([^-]*)-", _decode_match, s)


def get_mail_folders(user: str, password: str) -> list[tuple[str, str]]:
    folders = []
    mail = imaplib.IMAP4_SSL("imap.mail.ru", 993)
    try:
        mail.login(user, password)
        status, data = mail.list()
        if status != "OK" or not data:
            return [("INBOX", "INBOX")]

        pattern = re.compile(r'\((?P<flags>[^)]*)\)\s+"?(?P<delim>[^"\s]+)"?\s+(?P<name>.+)$')
        for item in data:
            if not item:
                continue
            line = item.decode("utf-8", errors="replace")
            m = pattern.match(line)
            if not m:
                continue
            if "\\Noselect" in m.group("flags"):
                continue
            raw_name = m.group("name").strip().strip('"')
            folders.append((decode_imap_utf7(raw_name), raw_name))
    finally:
        try:
            mail.logout()
        except Exception:
            pass

    folders.sort(key=lambda x: (0 if x[1].upper() == "INBOX" else 1, x[0].lower()))
    return folders or [("INBOX", "INBOX")]


ALLOWED_EXTS = (".pdf", ".jpg", ".jpeg", ".png")


def fetch_mail_attachments(user: str, password: str, raw_folder: str = "INBOX", limit: int = 15, only_unseen: bool = False):
    messages = []
    mail = imaplib.IMAP4_SSL("imap.mail.ru", 993)
    try:
        mail.login(user, password)
        folder_arg = f'"{raw_folder}"' if not (raw_folder.startswith('"') and raw_folder.endswith('"')) else raw_folder
        status, _ = mail.select(folder_arg, readonly=True)
        if status != "OK":
            raise RuntimeError(f"Не удалось открыть папку: {decode_imap_utf7(raw_folder)}")

        criteria = "UNSEEN" if only_unseen else "ALL"
        status, data = mail.search(None, criteria)
        if status != "OK" or not data or not data[0]:
            return []

        msg_ids = data[0].split()[-limit:]
        msg_ids.reverse()

        for msg_id in msg_ids:
            status, msg_data = mail.fetch(msg_id, "(RFC822)")
            if status != "OK" or not msg_data:
                continue

            msg = email.message_from_bytes(msg_data[0][1])
            attachments = []
            for part in msg.walk():
                if part.get_content_maintype() == "multipart":
                    continue
                filename = part.get_filename()
                if not filename:
                    continue
                filename = decode_mime_str(filename).strip()
                if not filename.lower().endswith(ALLOWED_EXTS):
                    continue
                payload = part.get_payload(decode=True)
                if payload:
                    attachments.append({"filename": filename, "bytes": payload})

            if attachments:
                messages.append(
                    {
                        "id": msg_id.decode(),
                        "subject": decode_mime_str(msg.get("Subject", "(без темы)")),
                        "from": decode_mime_str(msg.get("From", "")),
                        "date": decode_mime_str(msg.get("Date", "")),
                        "attachments": attachments,
                    }
                )
    finally:
        try:
            mail.logout()
        except Exception:
            pass

    return messages


def process_bytes_list_to_docs(file_items: list[tuple[str, bytes]]) -> list[PrimaryDocument]:
    """Распознаёт один или несколько документов из переданных байтов."""
    temp_paths = []
    try:
        for fname, fbytes in file_items:
            suffix = os.path.splitext(fname)[1] or ".pdf"
            with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as tmp:
                tmp.write(fbytes)
                temp_paths.append(tmp.name)

        return recognize_multiple_documents(temp_paths)
    finally:
        for p in temp_paths:
            if os.path.exists(p):
                os.remove(p)


def docs_to_zip_bytes(docs: list[PrimaryDocument]) -> tuple[bytes, int]:
    """Формирует ZIP-архив с XML для каждого документа из списка."""
    zip_buffer = io.BytesIO()
    with zipfile.ZipFile(zip_buffer, "w", zipfile.ZIP_DEFLATED) as zf:
        for idx, doc in enumerate(docs):
            xml_path = build_upd_xml(doc, output_dir=tempfile.gettempdir())
            base_name = os.path.basename(xml_path)
            with open(xml_path, "rb") as f:
                zf.writestr(f"{idx + 1}_{base_name}", f.read())
    return zip_buffer.getvalue(), len(docs)


# --- 1. Проверка пароля для входа ---
app_password = get_secret("APP_PASSWORD")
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

if "uploader_key" not in st.session_state:
    st.session_state["uploader_key"] = 0

# --- 2. Основной интерфейс ---
st.title("Распознавание документов в XML (формат ФНС 5.03)")

api_key = st.sidebar.text_input(
    "GEMINI_API_KEY",
    value=get_secret("GEMINI_API_KEY"),
    type="password",
    help="Ключ из Google AI Studio",
)
if api_key:
    os.environ["GEMINI_API_KEY"] = api_key

if app_password and st.sidebar.button("Выйти"):
    st.session_state["authenticated"] = False
    st.rerun()

tab_manual, tab_mail = st.tabs(["Загрузить вручную", "Из почты Mail.ru"])

# ==============================================================================
# ВКЛАДКА 1: РУЧНАЯ ЗАГРУЗКА (поддерживает 1 и несколько документов в файле)
# ==============================================================================
with tab_manual:
    uploaded_files = st.file_uploader(
        "Перетащите PDF (в т.ч. многостраничный с несколькими УПД) или фото (JPG, PNG)",
        type=["pdf", "jpg", "jpeg", "png"],
        accept_multiple_files=True,
        key=f"uploader_{st.session_state['uploader_key']}",
    )

    btn_col1, btn_col2, _ = st.columns([2, 2, 6])
    with btn_col1:
        recognize_clicked = st.button(
            "Распознать документ(ы)",
            type="primary",
            disabled=not uploaded_files,
            use_container_width=True,
        )
    with btn_col2:
        clear_clicked = st.button(
            "Очистить",
            disabled=(not uploaded_files and "docs" not in st.session_state),
            use_container_width=True,
        )

    if clear_clicked:
        st.session_state.pop("docs", None)
        st.session_state["uploader_key"] += 1
        st.rerun()

    if recognize_clicked and uploaded_files:
        if not os.environ.get("GEMINI_API_KEY"):
            st.warning("Введите GEMINI_API_KEY в левой панели.")
            st.stop()

        with st.spinner(f"Анализирую {len(uploaded_files)} файл(ов) через Gemini..."):
            try:
                file_items = [(uf.name, uf.read()) for uf in uploaded_files]
                docs = process_bytes_list_to_docs(file_items)
                st.session_state["docs"] = docs
            except Exception as e:
                st.error(f"Ошибка при распознавании: {e}")

    if "docs" in st.session_state and st.session_state["docs"]:
        docs: list[PrimaryDocument] = st.session_state["docs"]
        st.info(f"Найдено документов: **{len(docs)}**")

        if len(docs) > 1:
            zip_bytes, count = docs_to_zip_bytes(docs)
            st.download_button(
                label=f"Скачать ВСЕ {count} документов одним ZIP-архивом (без редактирования)",
                data=zip_bytes,
                file_name="upd_all_xml.zip",
                mime="application/zip",
                key="dl_all_manual_zip",
            )

        for d_idx, doc in enumerate(docs):
            title = f"Документ {d_idx + 1}: № {doc.doc_number} от {doc.doc_date} ({doc.seller.name})"
            with st.expander(title, expanded=(len(docs) == 1)):
                if doc.math_warnings:
                    st.error("Расхождения в математике:")
                    for w in doc.math_warnings:
                        st.write(f"- {w}")
                else:
                    st.success("Математика сошлась без ошибок.")

                col1, col2, col3 = st.columns(3)
                with col1:
                    funcs = ["СЧФДОП", "ДОП", "СЧФ"]
                    f_idx = funcs.index(doc.function) if doc.function in funcs else 0
                    doc.function = st.selectbox("Функция", funcs, index=f_idx, key=f"func_{d_idx}")
                with col2:
                    doc.doc_number = st.text_input("Номер", doc.doc_number, key=f"num_{d_idx}")
                with col3:
                    doc.doc_date = st.text_input("Дата (DD.MM.YYYY)", doc.doc_date, key=f"date_{d_idx}")

                c_seller, c_buyer = st.columns(2)
                with c_seller:
                    st.markdown("**Продавец**")
                    doc.seller.name = st.text_input("Наименование", doc.seller.name, key=f"sname_{d_idx}")
                    doc.seller.inn = st.text_input("ИНН", doc.seller.inn, key=f"sinn_{d_idx}")
                    doc.seller.kpp = st.text_input("КПП", doc.seller.kpp or "", key=f"skpp_{d_idx}")
                with c_buyer:
                    st.markdown("**Покупатель**")
                    doc.buyer.name = st.text_input("Наименование", doc.buyer.name, key=f"bname_{d_idx}")
                    doc.buyer.inn = st.text_input("ИНН", doc.buyer.inn, key=f"binn_{d_idx}")
                    doc.buyer.kpp = st.text_input("КПП", doc.buyer.kpp or "", key=f"bkpp_{d_idx}")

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
                edited_df = st.data_editor(
                    pd.DataFrame(items_data),
                    num_rows="dynamic",
                    use_container_width=True,
                    key=f"editor_{d_idx}",
                )

                if st.button("Сформировать XML", key=f"btn_xml_{d_idx}"):
                    new_items = []
                    for _, row in edited_df.iterrows():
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
                        key=f"dl_xml_{d_idx}",
                    )


# ==============================================================================
# ВКЛАДКА 2: ПОЧТА MAIL.RU
# ==============================================================================
with tab_mail:
    mail_user = get_secret("MAIL_USER")
    mail_pass = get_secret("MAIL_PASS")

    if not mail_user or not mail_pass:
        st.info(
            "Чтобы включить почту, добавьте `MAIL_USER` и `MAIL_PASS` (пароль для внешнего приложения Mail.ru) "
            "в **Settings → Secrets** на Streamlit Cloud."
        )
    else:
        f_col1, f_col2 = st.columns([3, 1])
        with f_col2:
            if st.button("Обновить папки", use_container_width=True):
                st.session_state.pop("mail_folders", None)

        if "mail_folders" not in st.session_state:
            with st.spinner("Загружаю список папок с Mail.ru..."):
                try:
                    st.session_state["mail_folders"] = get_mail_folders(mail_user, mail_pass)
                except Exception as e:
                    st.error(f"Не удалось получить список папок: {e}")
                    st.session_state["mail_folders"] = [("INBOX", "INBOX")]

        folder_pairs = st.session_state["mail_folders"]
        folder_map = {disp: raw for disp, raw in folder_pairs}

        with f_col1:
            selected_display = st.selectbox("Выберите папку клиента", options=list(folder_map.keys()), index=0)
            selected_raw_folder = folder_map[selected_display]

        c1, c2 = st.columns([2, 2])
        with c1:
            msg_limit = st.number_input("Сколько последних писем проверить", min_value=1, max_value=50, value=15)
        with c2:
            st.write("")
            st.write("")
            only_unseen = st.checkbox("Только непрочитанные", value=False)

        if st.button("Загрузить письма с вложениями", type="primary"):
            with st.spinner(f"Ищу вложения в папке «{selected_display}»..."):
                try:
                    msgs = fetch_mail_attachments(
                        mail_user, mail_pass, selected_raw_folder, int(msg_limit), only_unseen
                    )
                    st.session_state["mail_messages"] = msgs
                    st.session_state.pop("mail_result_zip", None)
                    st.session_state.pop("mail_result_single", None)
                    if not msgs:
                        st.warning(f"В папке «{selected_display}» писем с вложениями (PDF/JPG/PNG) не найдено.")
                except Exception as e:
                    st.error(f"Ошибка подключения к Mail.ru: {e}")

        msgs = st.session_state.get("mail_messages", [])
        if msgs:
            st.markdown("### Выберите нужные файлы")
            selected_files: list[tuple[str, bytes]] = []

            for m in msgs:
                with st.expander(f"**{m['subject']}** — {m['from']} ({m['date']})", expanded=True):
                    for idx, att in enumerate(m["attachments"]):
                        key = f"chk_{m['id']}_{idx}"
                        size_kb = len(att["bytes"]) / 1024
                        if st.checkbox(f"{att['filename']} ({size_kb:.0f} КБ)", key=key):
                            selected_files.append((att["filename"], att["bytes"]))

            if selected_files:
                st.write(f"Выбрано файлов: **{len(selected_files)}**")
                if st.button("Распознать выбранные (авто-разделение) → XML / ZIP", type="primary", use_container_width=True):
                    if not os.environ.get("GEMINI_API_KEY"):
                        st.warning("Введите GEMINI_API_KEY в левой панели.")
                        st.stop()
                    with st.spinner("Анализирую файлы и разделяю документы..."):
                        try:
                            docs = process_bytes_list_to_docs(selected_files)
                            if len(docs) == 1:
                                xml_path = build_upd_xml(docs[0], output_dir=tempfile.gettempdir())
                                with open(xml_path, "rb") as f:
                                    st.session_state["mail_result_single"] = (os.path.basename(xml_path), f.read())
                                st.session_state.pop("mail_result_zip", None)
                            elif len(docs) > 1:
                                zip_bytes, count = docs_to_zip_bytes(docs)
                                st.session_state["mail_result_zip"] = (zip_bytes, count)
                                st.session_state.pop("mail_result_single", None)
                            else:
                                st.warning("Документы не обнаружены.")
                        except Exception as e:
                            st.error(f"Ошибка: {e}")

                if "mail_result_single" in st.session_state:
                    xml_name, xml_bytes = st.session_state["mail_result_single"]
                    st.success(f"Найден 1 документ: {xml_name}")
                    st.download_button(
                        label="Скачать готовый XML",
                        data=xml_bytes,
                        file_name=xml_name,
                        mime="application/xml",
                        key="dl_mail_single",
                    )

                if "mail_result_zip" in st.session_state:
                    zip_bytes, count = st.session_state["mail_result_zip"]
                    st.success(f"Распознано документов: {count}")
                    st.download_button(
                        label=f"Скачать ZIP-архив ({count} XML)",
                        data=zip_bytes,
                        file_name="upd_xml_from_mail.zip",
                        mime="application/zip",
                        key="dl_mail_zip",
                    )
