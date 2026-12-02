import io
import html
import re
from urllib.parse import unquote, quote
import xml.etree.ElementTree as ET
import zipfile
import pandas as pd
import requests
import streamlit as st
import header
import warnings
import auth
import time

header.render_logo()
header.render_header()

LOCAL_DEVELOPMENT = st.secrets["local_development"]

st.set_page_config(page_title="Cognos Report Runner", page_icon="📊", layout="wide")

# Stop Python from complaining about response_mode='form_post'
warnings.filterwarnings(
    "ignore",
    message=".*form_post.*",
    category=UserWarning,
    module="msal.oauth2"
)

DEFAULT_BASE_URL = "http://css-cognos.reporting.powerschool.com/ibmcognos/bi"
DEFAULT_BROWSE_PATH = "Team Content"

MIME_TYPES = {
    "XLSX (spreadsheetML)": (
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "xlsx",
    ),
    "CSV": ("text/csv", "csv"),
    "PDF": ("application/pdf", "pdf"),
    "HTML": ("text/html", "html"),
    "XML": ("application/xml", "xml"),
}

FORMAT_URL_CODES = {
    "XLSX (spreadsheetML)": "spreadsheetML",
    "CSV": "CSV",
    "PDF": "PDF",
    "HTML": "HTML",
    "XML": "XML",
}

# Cognos LDX (layoutData/201310) prompt control tags (excluding p_btn / promptButton)
PROMPT_CONTROL_TYPES = {
    # Short p_* LDX body tags
    "p_date": "date",
    "p_dt": "datetime",
    "p_time": "time",
    "p_sel": "select",
    "p_value": "select",
    "p_txt": "text",
    "p_int": "text",
    "p_tree": "tree",
    "p_gen": "text",
    # Long LDX / locationReference tags
    "selectDate": "date",
    "selectDatePrompt": "date",
    "datePrompt": "date",
    "selectDateTime": "datetime",
    "selectDateTimePrompt": "datetime",
    "selectTime": "time",
    "selectTimePrompt": "time",
    "selectValue": "select",
    "valuePrompt": "select",
    "textBox": "text",
    "textBoxPrompt": "text",
    "selectInterval": "text",
    "selectIntervalPrompt": "text",
    "treePrompt": "tree",
    "generatedPrompt": "text",
}

DATE_FORMAT_OPTIONS = {
    "YYYY-MM-DD (ISO Date)": "%Y-%m-%d",
    "YYYY-MM-DDT00:00:00 (ISO DateTime)": "%Y-%m-%dT00:00:00",
    "MM/DD/YYYY (US Date)": "%m/%d/%Y",
}

REDIRECT_URI = st.secrets["azure"]["msal_redirect_uri"]
SCOPES = ["User.Read", "GroupMember.Read.All"]
FLOW_NAME = "Option B: Streamlit + MSAL (certificate)"
LOCAL_DEVELOPMENT = st.secrets["local_development"]
ALLOWED_LOCAL_USERS = st.secrets.get("allowed_local_users", [])

if LOCAL_DEVELOPMENT == "false":
    msal_client = auth.msal_app()
    flows = auth.pending_flows()
    qp = st.query_params
else:
    flows = {}
    qp = {}

# Coming back from Entra with ?code=...&state=...
if "code" in qp and "state" in qp and "msal_result" not in st.session_state:
    flow = flows.pop(qp["state"], None)
    if flow is None:
        st.error("Unknown or expired sign-in attempt - please try again.")
        st.query_params.clear()
        st.stop()
    result = msal_client.acquire_token_by_auth_code_flow(flow, qp.to_dict())
    st.query_params.clear()
    if "error" in result:
        st.error(f"{result['error']}: {result.get('error_description')}")
        st.stop()
    st.session_state["msal_result"] = result
    st.rerun()

result = st.session_state.get("msal_result")
# Not signed in: start a flow and link to Microsoft
if not result and LOCAL_DEVELOPMENT == "false":
    now = time.time()
    for s, f in list(flows.items()):  # drop abandoned flows after 10 minutes
        if now - f.get("_created", now) > 600:
            flows.pop(s, None)
    if "msal_auth_uri" not in st.session_state:
        flow = msal_client.initiate_auth_code_flow(SCOPES, redirect_uri=REDIRECT_URI)
        flow["_created"] = now
        flows[flow["state"]] = flow
        st.session_state["msal_auth_uri"] = flow["auth_uri"]
    st.write("Please sign-in to continue")
    st.markdown(
        f'<a href="{st.session_state["msal_auth_uri"]}" target="_self" '
        'style="display:inline-block;padding:.5em 1em;border-radius:.5em;background:#2f6feb;'
        'color:white;text-decoration:none">Sign in with Microsoft</a>',
        unsafe_allow_html=True,
    )
    st.stop()

# Local development: username/password sign-in against ALLOWED_LOCAL_USERS
if LOCAL_DEVELOPMENT == "true" and "local_user" not in st.session_state:
    with st.form("local_login"):
        st.caption("Local development sign-in")
        username = st.text_input("Username")
        password = st.text_input("Password", type="password")
        submitted = st.form_submit_button("Sign in")
    if submitted:
        username = username.strip().upper()
        expected = next((u["password"] for u in ALLOWED_LOCAL_USERS if u["username"] == username), None)
        if not username or not password:
            st.error("Please enter a username and password.")
        elif expected is None or not hmac.compare_digest(password.encode(), expected.encode()):
            st.error("Invalid username or password.")
        else:
            st.session_state["local_user"] = username
            st.rerun()
    st.stop()

# Signed in
if LOCAL_DEVELOPMENT == "false":
    claims = result.get("id_token_claims", {})
else:
    claims = {"preferred_username": st.session_state["local_user"], "groups": ["a94e8a69-24e9-49a0-a900-6d64b62d3e91"]}

user = claims["preferred_username"]
user_email = user
st.session_state["user_email"] = user_email
user_group_ids = list(claims.get("groups") or [])

# Admin group GUID — members see all categories
ADMIN_GROUP_ID = "a94e8a69-24e9-49a0-a900-6d64b62d3e91"


# Parse group GUIDs from the header (split groups and iterate if multiple groups)
# user_group_ids = [g.strip() for g in user_groups.split(",") if g.strip()]

# Determine which categories the user has access to
if ADMIN_GROUP_ID in user_group_ids:
    st.write(f"You are an admin in group {ADMIN_GROUP_ID}")
else:
    st.error(f"Access denied for user {user_email}. No accessible categories found: {user_group_ids}.")
    st.warning("No group membership detected. Contact your administrator.")
    st.stop()

st.caption(f":green[Logged in as user **{user}**]", text_alignment="center")


def get_secret(key: str, default=None):
    """Safely retrieves a key or section from st.secrets."""
    try:
        return st.secrets.get(key, default)
    except Exception:
        return default


def strip_ns(tag: str) -> str:
    """Strips XML namespace prefix from a tag name."""
    return tag.split("}", 1)[-1] if "}" in tag else tag


def check_rds_error(raw_bytes: bytes) -> None:
    """Inspects response bytes for Cognos RDS XML error payloads (<rds:error>) and raises a clean error."""
    if not raw_bytes:
        return
    head = raw_bytes[:1500].lstrip()
    if b"<rds:error" in head or b"<error" in head:
        try:
            root = ET.fromstring(raw_bytes)
            messages = []
            for elem in root.iter():
                if strip_ns(elem.tag) == "message" and elem.text and elem.text.strip():
                    messages.append(elem.text.strip())
            if messages:
                raise RuntimeError(f"Cognos RDS Error: {' | '.join(messages)}")
        except RuntimeError:
            raise
        except Exception:
            pass
        text_preview = raw_bytes.decode("utf-8", errors="replace")
        match = re.search(r"<(?:rds:)?message[^>]*>(.*?)</(?:rds:)?message>", text_preview, re.DOTALL)
        if match:
            raise RuntimeError(f"Cognos RDS Error: {match.group(1).strip()}")
        raise RuntimeError(f"Cognos RDS Error: {text_preview[:1000]}")


def authenticate_cognos(base_url: str, api_key: str) -> tuple[requests.Session, str]:
    """Authenticates against Cognos /bi/v1/login using CAMAPILoginKey."""
    session = requests.Session()
    login_url = f"{base_url.rstrip('/')}/v1/login"

    payload = {
        "parameters": [
            {
                "name": "CAMAPILoginKey",
                "value": api_key.strip(),
            }
        ]
    }
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
    }

    resp = session.post(login_url, json=payload, headers=headers, timeout=30)
    resp.raise_for_status()

    xsrf_token = session.cookies.get("XSRF-Token", "")
    if not session.cookies.get("cam_passport") and "cafContextId" not in resp.text:
        raise RuntimeError(
            "Login returned 200 OK, but no cam_passport cookie or cafContextId was found. "
            "Verify that your API key in secrets.toml is valid."
        )

    return session, xsrf_token


def build_rds_url(base_url: str, service: str, raw_path: str, suffix: str = "") -> str:
    """Builds a Cognos RDS URL supporting both /path/... and /searchPath/... formats."""
    clean = raw_path.strip().lstrip("/")
    if clean.startswith("path/"):
        mode = "path"
        target = clean[len("path/"):]
    elif clean.startswith("searchPath/"):
        mode = "searchPath"
        target = clean[len("searchPath/"):]
    elif clean.startswith("content") or "[@" in clean:
        mode = "searchPath"
        target = clean
    else:
        mode = "path"
        target = clean

    encoded_target = quote(target, safe="/@[]='_%")
    url = f"{base_url.rstrip('/')}/v1/disp/rds/{service}/{mode}/{encoded_target}"
    if suffix:
        url = f"{url}/{suffix.lstrip('/')}"
    return url


def extract_path_from_wsil_location(location_url: str) -> str:
    """Extracts canonical 'path/...' or 'searchPath/...' from a WSIL location URL."""
    if not location_url:
        return ""
    for marker in ("/rds/wsdl/", "/rds/wsil/", "/rds/outputFormat/", "/rds/reportData/"):
        if marker in location_url:
            tail = location_url.split(marker, 1)[1].split("?", 1)[0]
            if tail.startswith("path/"):
                return "path/" + unquote(tail[len("path/"):])
            if tail.startswith("searchPath/"):
                return "searchPath/" + unquote(tail[len("searchPath/"):])
            return unquote(tail)
    return ""


def discover_cognos_folder(
    session: requests.Session,
    base_url: str,
    xsrf_token: str,
    folder_path: str,
) -> tuple[list[dict], list[dict], str]:
    """Queries Cognos WSIL endpoint to list folders and reports inside a directory."""
    clean = folder_path.strip().lstrip("/")
    if not clean:
        wsil_url = f"{base_url.rstrip('/')}/v1/disp/rds/wsil"
    else:
        wsil_url = build_rds_url(base_url, "wsil", clean)

    headers = {"Accept": "application/xml, text/xml"}
    if xsrf_token:
        headers["X-XSRF-Token"] = xsrf_token

    resp = session.get(wsil_url, headers=headers, timeout=30)
    resp.raise_for_status()
    check_rds_error(resp.content)

    raw_xml = resp.content.decode("utf-8", errors="replace")
    root = ET.fromstring(resp.content)

    folders: list[dict] = []
    reports: list[dict] = []

    for elem in root.iter():
        tag = strip_ns(elem.tag)

        if tag == "link":
            location = elem.attrib.get("location", "")
            abstract_text = ""
            name_text = ""
            for child in elem:
                ctag = strip_ns(child.tag)
                if ctag == "abstract" and child.text:
                    abstract_text = child.text.strip()
                elif ctag == "name" and child.text:
                    name_text = child.text.strip()

            extracted = extract_path_from_wsil_location(location)
            display_path = extracted[len("path/"):] if extracted.startswith("path/") else extracted
            label = name_text or (display_path.rstrip("/").split("/")[-1] if display_path else abstract_text or "Folder")
            if extracted:
                folders.append({
                    "name": label,
                    "path": extracted,
                    "display_path": display_path,
                })

        elif tag == "service":
            name_text = ""
            abstract_text = ""
            location = ""
            for child in elem:
                ctag = strip_ns(child.tag)
                if ctag == "name" and child.text:
                    name_text = child.text.strip()
                elif ctag == "abstract" and child.text:
                    abstract_text = child.text.strip()
                elif ctag == "description":
                    loc = child.attrib.get("location", "")
                    if loc:
                        location = loc

            extracted = extract_path_from_wsil_location(location)
            display_path = extracted[len("path/"):] if extracted.startswith("path/") else extracted
            label = name_text or (display_path.rstrip("/").split("/")[-1] if display_path else abstract_text or "Report")

            if extracted:
                if "/wsil/" in location:
                    folders.append({
                        "name": label,
                        "path": extracted,
                        "display_path": display_path,
                    })
                else:
                    reports.append({
                        "name": label,
                        "path": extracted,
                        "display_path": display_path,
                    })

    folders.sort(key=lambda x: x["name"].lower())
    reports.sort(key=lambda x: x["name"].lower())
    return folders, reports, raw_xml


def parse_cognos_prompts(xml_bytes: bytes) -> list[dict]:
    """Parses Cognos LDX (layoutData/201310) reportPrompts XML using <pname> as canonical parameter name."""
    check_rds_error(xml_bytes)
    root = ET.fromstring(xml_bytes)

    ref_to_loc: dict[str, str] = {}
    for loc_ref in root.iter():
        if strip_ns(loc_ref.tag) == "locationReference":
            ref_id = ""
            loc_str = ""
            for child in loc_ref:
                ctag = strip_ns(child.tag)
                if ctag == "ref" and child.text:
                    ref_id = child.text.strip()
                elif ctag == "loc" and child.text:
                    loc_str = child.text.strip()
            if ref_id and loc_str:
                ref_to_loc[ref_id] = loc_str

    prompts: list[dict] = []
    seen_pnames: set[str] = set()
    last_label_text: str = ""

    for elem in root.iter():
        tag = strip_ns(elem.tag)

        if tag == "txt":
            for child in elem:
                if strip_ns(child.tag) == "val" and child.text and child.text.strip():
                    last_label_text = child.text.strip().rstrip(":")
                    break

        if tag in PROMPT_CONTROL_TYPES:
            control_kind = PROMPT_CONTROL_TYPES[tag]
            pname = ""
            elem_id = elem.attrib.get("id", "")
            ref_id = ""
            explicit_label = ""
            required = False
            multi_select = False
            is_range = False
            choices: list[dict] = []

            for child in elem.iter():
                ctag = strip_ns(child.tag)
                if ctag == "pname" and child.text and child.text.strip():
                    pname = child.text.strip()
                elif ctag == "id" and child.text and child.text.strip() and not elem_id:
                    elem_id = child.text.strip()
                elif ctag == "ref" and child.text and child.text.strip() and not ref_id:
                    ref_id = child.text.strip()
                elif ctag in ("label", "caption", "title") and child.text and child.text.strip():
                    explicit_label = child.text.strip().rstrip(":")
                elif ctag in ("req", "required") and child.text:
                    required = child.text.strip().lower() in ("true", "1", "yes")
                elif ctag in ("multi", "multiSelect") and child.text:
                    multi_select = child.text.strip().lower() in ("true", "1", "yes")
                elif ctag == "range" and child.text:
                    is_range = child.text.strip().lower() in ("true", "1", "yes")
                elif ctag == "DateTime" and child.text and child.text.strip().lower() == "true":
                    control_kind = "datetime"
                elif ctag == "sval":
                    # Preserve exact <use> whitespace (e.g., fixed-width employee IDs like 'E10015      ')
                    use_val = None
                    disp_val = None
                    for sub in child:
                        stag = strip_ns(sub.tag)
                        if stag in ("use", "useValue", "val") and sub.text is not None:
                            use_val = sub.text
                        elif stag in ("disp", "displayValue", "label") and sub.text is not None:
                            disp_val = sub.text.strip()
                    if use_val is not None:
                        choices.append({
                            "use": use_val,
                            "disp": disp_val if disp_val else use_val.strip(),
                        })

            if elem.attrib.get("required", "").lower() in ("true", "1"):
                required = True
            if elem.attrib.get("multiSelect", "").lower() in ("true", "1"):
                multi_select = True

            # Use <pname> directly; only fall back to <id> if <pname> is absent
            param_name = pname or elem_id
            if not param_name or param_name in seen_pnames:
                continue
            seen_pnames.add(param_name)

            # Build readable label from explicit label, adjacent table-cell text, or cleaned pname
            clean_pname_label = param_name[2:] if param_name.startswith("p_") else param_name
            ui_label = explicit_label or last_label_text or clean_pname_label
            last_label_text = ""

            # Cognos RDS URL query string ALWAYS requires a leading 'p_' prefix on the parameter name
            # (so pname='StartDate' -> 'p_StartDate', and pname='p_empID' -> 'p_p_empID')
            query_key = f"p_{param_name}"

            prompts.append({
                "pname": param_name,
                "query_key": query_key,
                "id": elem_id,
                "ref": ref_id,
                "loc": ref_to_loc.get(ref_id, ""),
                "label": ui_label,
                "type": control_kind,
                "raw_tag": tag,
                "required": required,
                "multi_select": multi_select,
                "range": is_range,
                "choices": choices,
            })

    return prompts


def inspect_report_prompts(
    session: requests.Session,
    base_url: str,
    xsrf_token: str,
    report_path: str,
) -> tuple[list[dict], str]:
    """Calls Cognos rds/reportPrompts to discover all prompt parameters for a report."""
    prompts_url = build_rds_url(base_url, "reportPrompts", report_path)
    headers = {"Accept": "application/xml, text/xml"}
    if xsrf_token:
        headers["X-XSRF-Token"] = xsrf_token

    resp = session.get(prompts_url, params={"v": "3"}, headers=headers, timeout=60)
    resp.raise_for_status()
    raw_xml = resp.content.decode("utf-8", errors="replace")
    prompts = parse_cognos_prompts(resp.content)
    return prompts, raw_xml


def normalize_cognos_datetime(val: str) -> str:
    """Converts date-like strings (YYYY-MM-DD, MM/DD/YYYY, with/without time) to CCYY-MM-DDThh:mm:ss."""
    from datetime import datetime

    s = val.strip()
    for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S",
                "%Y-%m-%dT%H:%M:%S.%f", "%m/%d/%Y %H:%M:%S"):
        try:
            return datetime.strptime(s, fmt).strftime("%Y-%m-%dT%H:%M:%S")
        except ValueError:
            continue
    return val


def run_cognos_report(
    session: requests.Session,
    base_url: str,
    xsrf_token: str,
    report_path: str,
    output_format_label: str,
    prompt_params: list[tuple[str, str]],
) -> tuple[bytes, str]:
    """Executes a Cognos report via the RDS outputFormat endpoint and returns (bytes, prepared_url)."""
    cognos_fmt = FORMAT_URL_CODES[output_format_label]
    report_url = build_rds_url(base_url, "outputFormat", report_path, cognos_fmt)

    # Use list of tuples so multi-select prompts can pass repeated p_<pname>=val parameters
    query_params: list[tuple[str, str]] = [("async", "off")]
    for key, val in prompt_params:
        if key.strip():
            # Always prefix with p_ for Cognos RDS URL parameter binding (even if pname starts with p_)
            param_key = f"p_{key.strip()}"
            query_params.append((param_key, val))

    headers = {}
    if xsrf_token:
        headers["X-XSRF-Token"] = xsrf_token

    # Encode spaces as %20 (not '+'): Cognos RDS does not decode '+' in parameter names,
    # so p_Pay+Period would leave the "Pay Period" prompt unresolved (RQP-DEF-0354).
    query_string = "&".join(
        f"{quote(k, safe='')}={quote(v, safe=':')}" for k, v in query_params
    )
    full_url = f"{report_url}?{query_string}"

    req = requests.Request("GET", full_url, headers=headers)
    prepared = session.prepare_request(req)
    resp = session.send(prepared, timeout=180)
    resp.raise_for_status()
    check_rds_error(resp.content)
    return resp.content, str(prepared.url)


def dataframe_to_xlsx_bytes(df: pd.DataFrame, sheet_name: str = "Report") -> bytes:
    """Converts a DataFrame into an in-memory .xlsx workbook."""
    output = io.BytesIO()
    with pd.ExcelWriter(output, engine="openpyxl") as writer:
        df.to_excel(writer, index=False, sheet_name=sheet_name)
    return output.getvalue()


def parse_cognos_csv(raw_bytes: bytes) -> pd.DataFrame:
    """Parses Cognos CSV output into a Pandas DataFrame."""
    check_rds_error(raw_bytes)
    for encoding in ("utf-8-sig", "utf-16", "latin-1"):
        try:
            text = raw_bytes.decode(encoding)
            lines = text.splitlines()
            first_line = lines[0] if lines else ""
            sep = "\t" if "\t" in first_line and "," not in first_line else ","
            return pd.read_csv(io.StringIO(text), sep=sep)
        except Exception:
            continue
    return pd.read_csv(io.BytesIO(raw_bytes))


def parse_cognos_spreadsheetml(raw_bytes: bytes) -> pd.DataFrame:
    """Parses Cognos spreadsheetML XML (or zipped .xlsx) into a DataFrame without requiring lxml."""
    check_rds_error(raw_bytes)

    if zipfile.is_zipfile(io.BytesIO(raw_bytes)):
        return pd.read_excel(io.BytesIO(raw_bytes))

    root = ET.fromstring(raw_bytes)
    all_rows: list[list[str]] = []

    for ws in root.iter():
        if strip_ns(ws.tag) != "Worksheet":
            continue
        for table in ws.iter():
            if strip_ns(table.tag) != "Table":
                continue
            for row in table:
                if strip_ns(row.tag) != "Row":
                    continue
                row_vals: list[str] = []
                col_idx = 0
                for cell in row:
                    if strip_ns(cell.tag) != "Cell":
                        continue
                    idx_attr = None
                    for k, v in cell.attrib.items():
                        if strip_ns(k) == "Index":
                            idx_attr = int(v)
                            break
                    if idx_attr is not None:
                        target_idx = idx_attr - 1
                        while col_idx < target_idx:
                            row_vals.append("")
                            col_idx += 1

                    cell_text = ""
                    for data_el in cell:
                        if strip_ns(data_el.tag) == "Data" and data_el.text is not None:
                            cell_text = data_el.text
                            break
                    row_vals.append(cell_text)
                    col_idx += 1

                if any(v.strip() != "" for v in row_vals):
                    all_rows.append(row_vals)
        if all_rows:
            break

    if not all_rows:
        return pd.DataFrame()

    header_idx = 0
    if len(all_rows) > 1:
        first_non_empty = sum(1 for v in all_rows[0] if v.strip() != "")
        second_non_empty = sum(1 for v in all_rows[1] if v.strip() != "")
        if first_non_empty == 1 and second_non_empty > 1:
            header_idx = 1

    raw_headers = all_rows[header_idx]
    data_rows = all_rows[header_idx + 1:]

    max_cols = max([len(raw_headers)] + [len(r) for r in data_rows])
    headers: list[str] = []
    seen_cols: dict[str, int] = {}
    for i in range(max_cols):
        h = raw_headers[i].strip() if i < len(raw_headers) and raw_headers[i].strip() else f"Column_{i + 1}"
        if h in seen_cols:
            seen_cols[h] += 1
            h = f"{h}_{seen_cols[h]}"
        else:
            seen_cols[h] = 0
        headers.append(h)

    padded_rows = [r + [""] * (max_cols - len(r)) for r in data_rows]
    df = pd.DataFrame(padded_rows, columns=headers)

    for col in df.columns:
        non_empty = df[col][df[col].str.strip() != ""]
        if not non_empty.empty:
            converted = pd.to_numeric(non_empty, errors="coerce")
            if converted.notna().all():
                df[col] = pd.to_numeric(df[col], errors="coerce")

    return df


def navigate_to_folder(new_path: str) -> None:
    """Callback to update folder path before widgets instantiate on rerun."""
    st.session_state["browse_folder_path"] = new_path
    st.session_state["trigger_folder_scan"] = True


def get_parent_folder(current_path: str) -> str:
    """Returns the parent directory for a Cognos path."""
    clean = current_path.strip().rstrip("/")
    if clean.startswith("path/"):
        clean = clean[len("path/"):]
    if "/" not in clean:
        return ""
    return clean.rsplit("/", 1)[0]


def render_dataframe_explorer(df: pd.DataFrame, file_name_base: str) -> None:
    """Renders interactive column filters and DataFrame view from persisted state."""
    st.divider()
    st.subheader("Interactive Data Explorer")

    with st.expander("🔍 Filter Data", expanded=True):
        search_text = st.text_input("Global text search across all columns", key="global_search")

        filter_cols = st.multiselect(
            "Select columns to filter by",
            options=list(df.columns),
            key="selected_filter_cols",
        )

        filtered_df = df.copy()

        if search_text.strip():
            mask = (
                filtered_df.astype(str)
                .apply(lambda col: col.str.contains(search_text.strip(), case=False, na=False))
                .any(axis=1)
            )
            filtered_df = filtered_df[mask]

        if filter_cols:
            cols_ui = st.columns(min(len(filter_cols), 3))
            for idx, col_name in enumerate(filter_cols):
                with cols_ui[idx % len(cols_ui)]:
                    if pd.api.types.is_numeric_dtype(filtered_df[col_name]):
                        valid_nums = df[col_name].dropna()
                        if not valid_nums.empty:
                            col_min = float(valid_nums.min())
                            col_max = float(valid_nums.max())
                            if col_min < col_max:
                                selected_range = st.slider(
                                    f"{col_name} range",
                                    min_value=col_min,
                                    max_value=col_max,
                                    value=(col_min, col_max),
                                    key=f"slider_{col_name}",
                                )
                                filtered_df = filtered_df[
                                    filtered_df[col_name].between(selected_range[0], selected_range[1])
                                ]
                            else:
                                st.caption(f"{col_name}: constant value ({col_min})")
                    else:
                        unique_vals = sorted(df[col_name].dropna().astype(str).unique().tolist())
                        selected_vals = st.multiselect(
                            f"{col_name} values",
                            options=unique_vals,
                            default=unique_vals,
                            key=f"multi_{col_name}",
                        )
                        filtered_df = filtered_df[
                            filtered_df[col_name].astype(str).isin(selected_vals)
                        ]

    m1, m2, m3 = st.columns(3)
    m1.metric("Filtered Rows", f"{len(filtered_df):,}", delta=f"{len(filtered_df) - len(df):,} vs total")
    m2.metric("Total Rows", f"{len(df):,}")
    m3.metric("Columns", f"{len(filtered_df.columns)}")

    st.dataframe(filtered_df, width="stretch")

    dl_col1, dl_col2 = st.columns(2)
    with dl_col1:
        st.download_button(
            label="⬇️ Download Filtered Data as CSV",
            data=filtered_df.to_csv(index=False).encode("utf-8-sig"),
            file_name=f"{file_name_base}_filtered.csv",
            mime="text/csv",
            width="stretch",
        )
    with dl_col2:
        st.download_button(
            label="⬇️ Download Filtered Data as Excel (.xlsx)",
            data=dataframe_to_xlsx_bytes(filtered_df, sheet_name="Filtered Data"),
            file_name=f"{file_name_base}_filtered.xlsx",
            mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            width="stretch",
        )


# --- Initialize Session State Defaults ---
if "browse_folder_path" not in st.session_state:
    st.session_state["browse_folder_path"] = DEFAULT_BROWSE_PATH
if "trigger_folder_scan" not in st.session_state:
    st.session_state["trigger_folder_scan"] = False

# --- Load Secrets ---
secret_base_url = str(get_secret("cognos_base_url", DEFAULT_BASE_URL))
secret_api_key = str(get_secret("cognos_api_key", ""))

# --- Sidebar ---
with st.sidebar:
    st.header("1. Connection & Auth")
    base_url = st.text_input("Cognos BI Base URL", value=secret_base_url)

    if secret_api_key:
        st.success("API Key loaded from `.streamlit/secrets.toml`")
        api_key = secret_api_key
    else:
        st.warning("`cognos_api_key` not found in `secrets.toml`. Enter it below:")
        api_key = st.text_input("Cognos API Key", type="password")

    if st.button("Test Login", width="stretch"):
        if not api_key:
            st.error("Please provide a Cognos API Key.")
        else:
            try:
                with st.spinner("Authenticating..."):
                    sess, token = authenticate_cognos(base_url, api_key)
                    st.session_state["cognos_session"] = sess
                    st.session_state["xsrf_token"] = token
                st.success("Authenticated! Session active.")
            except Exception as exc:
                st.error(f"Authentication failed: {exc}")

    if "cognos_session" in st.session_state:
        st.info("Cognos session active in memory.")
        if st.button("Clear Session & Data", width="stretch"):
            for key in (
                "cognos_session",
                "xsrf_token",
                "report_df",
                "report_bytes",
                "report_format",
                "report_filename",
                "last_request_url",
                "discovered_folders",
                "discovered_reports",
                "discovered_wsil_xml",
                "discovered_prompts",
                "discovered_prompt_xml",
                "inspected_report_path",
            ):
                st.session_state.pop(key, None)
            st.rerun()

# --- Main UI ---
st.title("📊 Cognos Analytics Report Runner")

search_path = ""
default_filename = "cognos_report"

st.subheader("📁 Browse Cognos Directory")

nav_col1, nav_col2, nav_col3 = st.columns([5, 1, 1])
with nav_col1:
    folder_input = st.text_input(
        "Cognos Directory Path",
        key="browse_folder_path",
        help="Examples: 'Team Content', 'Team Content/HRPY Reports', or leave blank for root.",
    )
with nav_col2:
    st.write("")
    st.write("")
    scan_clicked = st.button("Scan Folder", type="primary", width="stretch")
with nav_col3:
    st.write("")
    st.write("")
    parent_path = get_parent_folder(folder_input)
    st.button(
        "⬆️ Up",
        disabled=(not folder_input.strip()),
        width="stretch",
        on_click=navigate_to_folder,
        args=(parent_path,),
    )

should_scan = scan_clicked or st.session_state.pop("trigger_folder_scan", False)

if should_scan:
    if not api_key:
        st.error("Missing Cognos API Key. Add `cognos_api_key` to `.streamlit/secrets.toml` or enter it in the sidebar.")
    else:
        try:
            with st.spinner(f"Scanning '{folder_input or 'Root'}'..."):
                if "cognos_session" not in st.session_state:
                    sess, token = authenticate_cognos(base_url, api_key)
                    st.session_state["cognos_session"] = sess
                    st.session_state["xsrf_token"] = token
                else:
                    sess = st.session_state["cognos_session"]
                    token = st.session_state.get("xsrf_token", "")

                folders, reports, raw_wsil = discover_cognos_folder(
                    session=sess,
                    base_url=base_url,
                    xsrf_token=token,
                    folder_path=folder_input,
                )
                st.session_state["discovered_folders"] = folders
                st.session_state["discovered_reports"] = reports
                st.session_state["discovered_wsil_xml"] = raw_wsil
        except Exception as exc:
            st.error(f"Folder scan failed: {exc}")

discovered_folders = st.session_state.get("discovered_folders", [])
discovered_reports = st.session_state.get("discovered_reports", [])

if discovered_folders:
    st.caption("**Subfolders (click to open):**")
    f_cols = st.columns(min(len(discovered_folders), 4))
    for idx, f_item in enumerate(discovered_folders):
        with f_cols[idx % len(f_cols)]:
            st.button(
                f"📂 {f_item['name']}",
                key=f"sub_{idx}_{f_item['path']}",
                width="stretch",
                on_click=navigate_to_folder,
                args=(f_item["display_path"],),
            )

if discovered_reports:
    report_map = {f"{r['name']}  ({r['display_path']})": r for r in discovered_reports}
    selected_discovered_label = st.selectbox(
        f"Discovered Reports ({len(discovered_reports)} found)",
        options=list(report_map.keys()),
    )
    chosen_report = report_map[selected_discovered_label]
    search_path = chosen_report["path"]
    default_filename = re.sub(r"[^a-zA-Z0-9_-]+", "_", chosen_report["name"]).strip("_").lower() or "cognos_report"
    st.caption(f"**Selected Report Path:** `{chosen_report['display_path']}`")
elif "discovered_reports" in st.session_state:
    st.info("No reports found directly in this folder. Open a subfolder above or try another path.")



# --- Prompt Inspection & Dynamic Inputs ---
st.divider()
st.subheader("🎯 Report Prompts & Parameters")

# Auto-inspect when the report selection changes; track attempts so a failing report isn't retried every rerun
auto_inspect = bool(search_path.strip()) and st.session_state.get("last_inspect_attempt") != search_path

if auto_inspect:
    if not api_key:
        st.error("Missing Cognos API Key. Add `cognos_api_key` to `.streamlit/secrets.toml` or enter it in the sidebar.")
    else:
        st.session_state["last_inspect_attempt"] = search_path
        try:
            with st.spinner("Inspecting report prompt definitions..."):
                if "cognos_session" not in st.session_state:
                    sess, token = authenticate_cognos(base_url, api_key)
                    st.session_state["cognos_session"] = sess
                    st.session_state["xsrf_token"] = token
                else:
                    sess = st.session_state["cognos_session"]
                    token = st.session_state.get("xsrf_token", "")

                prompts_found, prompt_xml = inspect_report_prompts(
                    session=sess,
                    base_url=base_url,
                    xsrf_token=token,
                    report_path=search_path,
                )
                st.session_state["discovered_prompts"] = prompts_found
                st.session_state["discovered_prompt_xml"] = prompt_xml
                st.session_state["inspected_report_path"] = search_path
        except Exception as exc:
            st.error(f"Failed to inspect report prompts: {exc}")


discovered_prompts = (
    st.session_state.get("discovered_prompts", [])
    if st.session_state.get("inspected_report_path") == search_path
    else []
)

dynamic_prompt_values: list[tuple[str, str]] = []
trim_prompt_whitespace = False

if discovered_prompts:
    st.success(f"Discovered {len(discovered_prompts)} prompt parameter(s) from `<pname>`:")

    summary_rows = [
        {
            "UI Label": p["label"],
            "Cognos <pname>": p["pname"],
            "URL Query Key": p["query_key"],
            "Control Type": f"{p['type']} (<{p['raw_tag']}>)",
            "Required": "Yes" if p["required"] else "No",
            "Choices": len(p["choices"]),
        }
        for p in discovered_prompts
    ]
    st.dataframe(pd.DataFrame(summary_rows), width="stretch", hide_index=True)

    opt_col1, opt_col2 = st.columns(2)
    with opt_col1:
        has_date_prompt = any(p["type"] in ("date", "datetime") for p in discovered_prompts)
        if has_date_prompt:
            selected_date_fmt_label = st.selectbox(
                "Date Format Sent to Cognos",
                options=list(DATE_FORMAT_OPTIONS.keys()),
                # Cognos datetime prompts reject plain dates (QE-DEF-0383); default to CCYY-MM-DDThh:mm:ss
                index=1 if any(p["type"] == "datetime" for p in discovered_prompts) else 0,
            )
            date_strftime = DATE_FORMAT_OPTIONS[selected_date_fmt_label]
        else:
            date_strftime = "%Y-%m-%d"
    with opt_col2:
        has_choice_prompt = any(bool(p["choices"]) for p in discovered_prompts)
        if has_choice_prompt:
            trim_prompt_whitespace = st.checkbox(
                "Trim trailing spaces from choice values",
                value=False,
                help="Keep unchecked if Cognos expects fixed-width padded IDs (e.g., 'E10015      ').",
            )

    p_cols = st.columns(min(len(discovered_prompts), 2))
    for idx, p_info in enumerate(discovered_prompts):
        with p_cols[idx % len(p_cols)]:
            req_badge = " *(Required)*" if p_info["required"] else ""
            field_label = f"{p_info['label']}{req_badge}"
            pname = p_info["pname"]
            widget_key = f"prompt_val_{search_path}_{pname}"

            if p_info["choices"]:
                choice_labels = [c["disp"] for c in p_info["choices"]]
                label_to_use = {c["disp"]: c["use"] for c in p_info["choices"]}
                if p_info["multi_select"]:
                    selected_disps = st.multiselect(
                        field_label,
                        options=choice_labels,
                        key=widget_key,
                        help=f"Cognos <pname>: {pname} | Sent as URL parameter: {p_info['query_key']}",
                    )
                    for disp in selected_disps:
                        raw_use = label_to_use[disp]
                        final_val = raw_use.strip() if trim_prompt_whitespace else raw_use
                        dynamic_prompt_values.append((pname, final_val))
                else:
                    options_with_blank = [""] + choice_labels if not p_info["required"] else choice_labels
                    selected_disp = st.selectbox(
                        field_label,
                        options=options_with_blank,
                        key=widget_key,
                        help=f"Cognos <pname>: {pname} | Sent as URL parameter: {p_info['query_key']}",
                    )
                    if selected_disp:
                        raw_use = label_to_use[selected_disp]
                        final_val = raw_use.strip() if trim_prompt_whitespace else raw_use
                        dynamic_prompt_values.append((pname, final_val))
            elif p_info["type"] in ("date", "datetime") and p_info.get("range"):
                # Range prompts need both bounds, sent as Cognos selectChoices XML
                d1, d2 = st.columns(2)
                start_date = d1.date_input(f"{field_label} – From", key=f"{widget_key}_from")
                end_date = d2.date_input(f"{field_label} – To", key=f"{widget_key}_to")
                if start_date and end_date:
                    s = normalize_cognos_datetime(start_date.strftime("%Y-%m-%d"))
                    e = normalize_cognos_datetime(end_date.strftime("%Y-%m-%d"))
                    range_xml = (
                        "<selectChoices><selectBoundRange>"
                        f'<start useValue="{s}" displayValue="{s}"/>'
                        f'<end useValue="{e}" displayValue="{e}"/>'
                        "</selectBoundRange></selectChoices>"
                    )
                    dynamic_prompt_values.append((pname, range_xml))
            elif p_info["type"] in ("date", "datetime"):
                picked_date = st.date_input(
                    field_label,
                    key=widget_key,
                    help=f"Cognos <pname>: {pname} | Sent as URL parameter: {p_info['query_key']}",
                )
                if picked_date:
                    formatted_date = picked_date.strftime(date_strftime)
                    dynamic_prompt_values.append((pname, formatted_date))
            else:
                entered_val = st.text_input(
                    field_label,
                    key=widget_key,
                    help=f"Cognos <pname>: {pname} | Sent as URL parameter: {p_info['query_key']}",
                )
                if entered_val.strip():
                    dynamic_prompt_values.append((pname, entered_val.strip()))
elif st.session_state.get("inspected_report_path") == search_path:
    st.info("No interactive prompt controls were detected on prompt pages for this report.")


# --- Execution Settings ---
st.divider()
col1, col2 = st.columns(2)
with col1:
    output_format = st.selectbox("Output Format", options=list(MIME_TYPES.keys()), index=0)
with col2:
    file_name_base = st.text_input("Download File Name (without extension)", value=default_filename)

if st.button("Run Report", type="primary", width="stretch"):
    if not api_key:
        st.error("Missing Cognos API Key. Add `cognos_api_key` to `.streamlit/secrets.toml` or enter it in the sidebar.")
    elif not search_path.strip():
        st.error("Please select or enter a valid Report Path.")
    else:
        combined_params: list[tuple[str, str]] = list(dynamic_prompt_values)

        try:
            with st.spinner("Authenticating and running report..."):
                if "cognos_session" not in st.session_state:
                    sess, token = authenticate_cognos(base_url, api_key)
                    st.session_state["cognos_session"] = sess
                    st.session_state["xsrf_token"] = token
                else:
                    sess = st.session_state["cognos_session"]
                    token = st.session_state.get("xsrf_token", "")

                report_bytes, executed_url = run_cognos_report(
                    session=sess,
                    base_url=base_url,
                    xsrf_token=token,
                    report_path=search_path,
                    output_format_label=output_format,
                    prompt_params=combined_params,
                )

            st.session_state["report_bytes"] = report_bytes
            st.session_state["report_format"] = output_format
            st.session_state["report_filename"] = file_name_base
            st.session_state["last_request_url"] = executed_url

            if output_format == "CSV":
                st.session_state["report_df"] = parse_cognos_csv(report_bytes)
            elif output_format == "XLSX (spreadsheetML)":
                st.session_state["report_df"] = parse_cognos_spreadsheetml(report_bytes)
            else:
                st.session_state.pop("report_df", None)

            for k in list(st.session_state.keys()):
                if k.startswith(("slider_", "multi_")) or k in ("selected_filter_cols", "global_search"):
                    st.session_state.pop(k, None)

            st.success(f"Report generated successfully ({len(report_bytes):,} bytes).")

        except requests.HTTPError as http_err:
            if http_err.response is not None and http_err.response.status_code in (401, 403):
                st.session_state.pop("cognos_session", None)
                st.session_state.pop("xsrf_token", None)
            body = http_err.response.text if http_err.response is not None else str(http_err)
            # Pull every Cognos messageString so the specific unresolved prompt name isn't truncated away
            body = html.unescape(body)
            messages = re.findall(r"<[^>]*messageString[^>]*>(.*?)</[^>]*messageString>", body, re.S)
            st.error(f"HTTP Error: {http_err}")
            if http_err.request is not None:
                st.caption(f"Request URL: {http_err.request.url}")
            if messages:
                st.markdown("**Cognos messages:**\n" + "\n".join(f"- {m.strip()}" for m in messages))
            with st.expander("Full error response"):
                st.code(body, language="xml")
        except Exception as exc:
            st.error(f"Failed to run report: {exc}")

# --- Render Persisted Results Outside Button Block ---
if "report_bytes" in st.session_state:
    persisted_bytes = st.session_state["report_bytes"]
    persisted_fmt = st.session_state["report_format"]
    persisted_name = st.session_state["report_filename"]
    mime_type, ext = MIME_TYPES[persisted_fmt]

    if "last_request_url" in st.session_state:
        with st.expander("Debug: Executed Cognos Request URL"):
            st.code(st.session_state["last_request_url"], language="text")

    download_bytes = persisted_bytes
    if (
        persisted_fmt == "XLSX (spreadsheetML)"
        and "report_df" in st.session_state
        and not zipfile.is_zipfile(io.BytesIO(persisted_bytes))
    ):
        download_bytes = dataframe_to_xlsx_bytes(st.session_state["report_df"], sheet_name="Report")

    if persisted_fmt == "PDF":
        st.subheader("PDF Preview")
        # Render pages to images: browsers block data: URL PDF iframes, and st.pdf needs an extra package
        try:
            import pypdfium2 as pdfium

            pdf_doc = pdfium.PdfDocument(persisted_bytes)
            page_count = len(pdf_doc)
            max_pages = 25
            for i in range(min(page_count, max_pages)):
                page_img = pdf_doc[i].render(scale=1.5).to_pil()
                # Fixed display width so pages don't scale up to fill wide windows
                st.image(page_img, caption=f"Page {i + 1} of {page_count}", width=800)
            if page_count > max_pages:
                st.info(f"Showing first {max_pages} of {page_count} pages. Download the PDF to see all pages.")
            pdf_doc.close()
        except Exception as exc:
            st.warning(f"Unable to preview PDF ({exc}). Use the download button below.")

    st.download_button(
        label=f"⬇️ Download {persisted_name}.{ext}",
        data=download_bytes,
        file_name=f"{persisted_name}.{ext}",
        mime=mime_type,
        width="stretch",
    )

    if persisted_fmt in ("CSV", "XLSX (spreadsheetML)") and "report_df" in st.session_state:
        render_dataframe_explorer(st.session_state["report_df"], persisted_name)
    elif persisted_fmt == "HTML":
        st.subheader("HTML Preview")
        st.iframe(persisted_bytes.decode("utf-8", errors="replace"), height=500)
