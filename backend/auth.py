"""輕量管理保護鎖

設定環境變數 ADMIN_PASSWORD 時啟用：
- 所有查詢（GET）與下載 CSV 維持公開免密碼
- 新增／刪除路線、匯入資料、開關自動蒐集、儲存與核定排班方案等寫入動作，需帶正確密碼
- 本機未設定 ADMIN_PASSWORD 時預設不啟用密碼鎖，保持開箱即用
"""
import hmac
import os

from fastapi import Header, HTTPException


def get_admin_password() -> str:
    return os.environ.get("ADMIN_PASSWORD", "").strip()


def is_protected() -> bool:
    return bool(get_admin_password())


def check_token(candidate: str | None) -> bool:
    expected = get_admin_password()
    if not expected:
        return True
    if not candidate:
        return False
    return hmac.compare_digest(candidate.strip(), expected)


def extract_password(x_admin_password: str | None, authorization: str | None) -> str | None:
    if x_admin_password:
        return x_admin_password
    if authorization and authorization.lower().startswith("bearer "):
        return authorization[7:].strip()
    return None


def require_admin(
    x_admin_password: str | None = Header(default=None),
    authorization: str | None = Header(default=None),
) -> None:
    if not is_protected():
        return
    token = extract_password(x_admin_password, authorization)
    if not check_token(token):
        raise HTTPException(status_code=401, detail="此操作需要管理員解鎖，請先在右上角輸入管理密碼")
