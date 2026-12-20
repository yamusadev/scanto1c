            xml_bytes = f.read()
        return os.path.basename(xml_path), xml_bytes
    finally:
        for p in temp_paths:
            if os.path.exists(p):
                os.remove(p)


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

