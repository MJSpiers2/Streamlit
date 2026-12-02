import json
import ssl
import urllib.request
import urllib.parse
import streamlit as st
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.backends import default_backend
import msal
import requests


TENANT_ID = st.secrets["azure"]["tenant_id"]
CLIENT_ID = st.secrets["azure"]["client_id"]
AUTHORITY = f"https://login.microsoftonline.com/{TENANT_ID}"
MSAL_CERT_KEY_FILE = st.secrets["azure"]["msal_cert_key_file"]
MSAL_CERT_FILE = st.secrets["azure"]["msal_cert_file"]
LOCAL_DEVELOPMENT = st.secrets["local_development"]


@st.cache_resource
def get_snowflake_private_key():
    """Extracts and prepares the RSA private key from Streamlit secrets."""
    # Fetch connection configurations from st.secrets
    conn_secrets = st.secrets["connections"]["snowflake_cert"]
    
    # Encode key string to bytes
    private_key_data = conn_secrets["private_key"].encode()
    
    # Fetch optional passphrase if the key is encrypted
    passphrase = conn_secrets.get("private_key_passphrase")
    passphrase_bytes = passphrase.encode() if passphrase else None

    # Load the private key using the cryptography package
    private_key_obj = serialization.load_pem_private_key(
        private_key_data,
        password=passphrase_bytes,
        backend=default_backend()
    )
    
    # Convert back to the required raw DER format for the Snowflake driver
    return private_key_obj.private_bytes(
        encoding=serialization.Encoding.DER,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption()
    )


@st.cache_resource(ttl=300, show_spinner="Connecting to Snowflake")
def get_snowflake_connection():
    if LOCAL_DEVELOPMENT == "true":
        conn = st.connection("snowflake")
    else:
        conn = st.connection ("snowflake_cert", type="snowflake", private_key=get_snowflake_private_key ())

    return conn


@st.cache_resource
def msal_app() -> msal.ConfidentialClientApplication:
    with open(MSAL_CERT_KEY_FILE) as k, open(MSAL_CERT_FILE) as c:
        # public_certificate => MSAL computes the SHA-256 thumbprint and signs
        # with PS256 + x5t#S256 (+ x5c), which is what Entra recommends.
        credential = {"private_key": k.read(), "public_certificate": c.read()}
    return msal.ConfidentialClientApplication(CLIENT_ID, authority=AUTHORITY, client_credential=credential)


@st.cache_resource
def pending_flows() -> dict[str, dict]:
    """Server-side store for in-flight auth-code flows, keyed by `state`.

    The redirect back from Entra opens a brand-new Streamlit session, so the
    flow (state, nonce, PKCE verifier) can't live in st.session_state.
    """
    return {}


@st.cache_data(ttl=300, show_spinner="Looking up group names in Microsoft Graph...")
def graph_groups(access_token: str) -> tuple[list[dict], str | None]:
    """Return (groups, error) for the signed-in user via Graph transitiveMemberOf."""
    try:
        r = requests.get(GRAPH_MEMBER_OF, headers={"Authorization": f"Bearer {access_token}"}, timeout=10)
    except requests.RequestException as exc:
        return [], str(exc)
    if r.status_code != 200:
        return [], f"Graph returned {r.status_code}: {r.text[:300]}"
    rows = []
    for obj in r.json().get("value", []):
        kind = obj.get("@odata.type", "").rsplit(".", 1)[-1]
        is_role = kind == "directoryRole"
        rows.append({
            # Role names need RoleManagement.Read.Directory; GroupMember.Read.All only returns the id.
            "displayName": obj.get("displayName") or ("(directory role - name not readable with GroupMember.Read.All)" if is_role else None),
            "type": "directory role" if is_role else ("security group" if obj.get("securityEnabled") else "Microsoft 365 / distribution group"),
            "id": obj.get("id"),
        })
    return sorted(rows, key=lambda r: (r["type"], r["displayName"] or "")), None
