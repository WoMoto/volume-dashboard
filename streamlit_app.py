"""
streamlit_app.py - 거래량 대시보드 v7
v6에서 추가/변경:
- 신규 멤버 추가하기: 이미 있는 UID면 자동 병합/업그레이드 (중복 행 방지)
  - 예: 지표만 + 폼에서 트레이딩룸만 체크 → 트레이딩룸+지표로 업그레이드
- 중복 UID 스캔 기능 (구조 문제 있는 UID 찾아냄)
- 표시 메시지 개선 (신규/업그레이드/변경없음/에러 명확히 구분)
"""

import json
import hmac
import hashlib
import base64
from datetime import datetime, timezone, timedelta

import requests
import pandas as pd
import streamlit as st
import gspread
from google.oauth2.service_account import Credentials


VOLUME_THRESHOLD = 50_000
PERIOD_LABEL = "이번 달"
OKX_API_BASE = "https://www.okx.com"

# 통합 관리대장
SHEET_ID = "1kahCWtaZ35pbCa7XMBcrPNEXsGTQ28XTCTYA8qmL-uY"
SHEET_TAB = "통합 관리대장"

# 시트 컬럼 (1-based, A=1)
COL_UID = 1        # A
COL_NICK = 2       # B
COL_GUBUN = 3      # C
COL_ROOM_DATE = 4  # D
COL_SEED = 5       # E
COL_IND_DATE = 6   # F
COL_CONFIRMED = 7  # G
COL_EXCLUDED = 8   # H
COL_TELEGRAM_ID = 9         # I (메모 자리 대체)
COL_LAST_30D_VOL = 10       # J
COL_LAST_30D_UPDATED = 11   # K
COL_DEPOSIT = 12            # L (누적 입금액)

# 누적 입금액 하이라이트 임계값 (이 금액 이상이면 L열 셀 노란색 하이라이트)
DEPOSIT_HIGHLIGHT_THRESHOLD = 10_000

LEDGER_COLS = [
    "트뷰 닉네임", "구분", "트레이딩룸 입장일", "입장시드",
    "지표 지급날짜", "실제 입장확인", "제외일", "텔레그램 아이디",
    "최근 30일 거래량", "갱신일시", "누적 입금액",
]
GUBUN_OPTIONS = ["트레이딩룸+지표", "트레이딩룸만", "지표만", "제외"]

SCOPES = [
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/drive",
]
KST = timezone(timedelta(hours=9))

# 우리 소속으로 인정할 어필리에이트 코드 목록
# (K2110 같은 하위 인플루언서 코드는 여기 넣지 않음)
# - 41888826: 계정A 메인
# - BULDAN: 계정B 메인
# - DANTARANG: 계정A 하위 sub
# - TRADFIEVENT: 계정B 하위 sub
OUR_AFFILIATE_CODES = {"41888826", "BULDAN", "DANTARANG", "TRADFIEVENT"}


def _today_str():
    now = datetime.now(KST)
    return f"{now.year}. {now.month}. {now.day}"


def merge_gubun(existing, adding):
    """기존 구분 + 폼에서 새로 체크한 구분 → 최종 구분."""
    has_room = "트레이딩룸" in existing or "트레이딩룸" in adding
    has_ind = "지표" in existing or "지표" in adding
    if has_room and has_ind:
        return "트레이딩룸+지표"
    if has_room:
        return "트레이딩룸만"
    if has_ind:
        return "지표만"
    return existing


# ═══════════════════════════════════════════
# 비밀번호 잠금
# ═══════════════════════════════════════════

def check_password():
    def _on_change():
        if st.session_state.get("_pwd_input") == st.secrets.get("DASHBOARD_PASSWORD"):
            st.session_state["_pwd_ok"] = True
        else:
            st.session_state["_pwd_ok"] = False

    if st.session_state.get("_pwd_ok"):
        return True

    st.title("🔒 거래량 관리")
    st.text_input("비밀번호", type="password", key="_pwd_input", on_change=_on_change)
    if st.session_state.get("_pwd_ok") is False:
        st.error("비밀번호가 틀려요")
    return False


# ═══════════════════════════════════════════
# OKX
# ═══════════════════════════════════════════

def load_accounts():
    accounts = []
    try:
        a = st.secrets["okx_a"]
        accounts.append({
            "name": "계정A", "api_key": a["api_key"],
            "secret_key": a["secret_key"], "passphrase": a["passphrase"],
        })
    except Exception:
        pass
    try:
        b = st.secrets["okx_b"]
        accounts.append({
            "name": "계정B", "api_key": b["api_key"],
            "secret_key": b["secret_key"], "passphrase": b["passphrase"],
        })
    except Exception:
        pass
    return accounts


def _signature(timestamp, method, path, secret):
    message = timestamp + method + path
    mac = hmac.new(secret.encode(), message.encode(), hashlib.sha256)
    return base64.b64encode(mac.digest()).decode()


def _check_uid(uid, account):
    timestamp = datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%S.000Z')
    path = f"/api/v5/affiliate/invitee/detail?uid={uid}"
    sig = _signature(timestamp, "GET", path, account["secret_key"])
    headers = {
        "OK-ACCESS-KEY": account["api_key"],
        "OK-ACCESS-SIGN": sig,
        "OK-ACCESS-TIMESTAMP": timestamp,
        "OK-ACCESS-PASSPHRASE": account["passphrase"],
    }
    try:
        res = requests.get(OKX_API_BASE + path, headers=headers, timeout=10)
        return res.json()
    except requests.exceptions.Timeout:
        return {"code": "error", "msg": "OKX API 타임아웃"}
    except requests.exceptions.RequestException as e:
        return {"code": "error", "msg": f"요청 실패: {e}"}
    except ValueError as e:
        return {"code": "error", "msg": f"응답 파싱 실패: {e}"}


def call_invitee_list_page(account, page=1, limit=100, periodType="last_30d"):
    """/list 엔드포인트 한 페이지 뽑기."""
    from urllib.parse import urlencode
    timestamp = datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%S.000Z')
    query = urlencode({
        "limit": str(limit),
        "page": str(page),
        "periodType": periodType,
    })
    path = f"/api/v5/affiliate/invitee/list?{query}"
    sig = _signature(timestamp, "GET", path, account["secret_key"])
    headers = {
        "OK-ACCESS-KEY": account["api_key"],
        "OK-ACCESS-SIGN": sig,
        "OK-ACCESS-TIMESTAMP": timestamp,
        "OK-ACCESS-PASSPHRASE": account["passphrase"],
    }
    try:
        res = requests.get(OKX_API_BASE + path, headers=headers, timeout=15)
        return res.json()
    except requests.exceptions.Timeout:
        return {"code": "error", "msg": "timeout"}
    except Exception as e:
        return {"code": "error", "msg": str(e)}


def _safe_float(value, default=0.0):
    try:
        return float(value) if value else default
    except (ValueError, TypeError):
        return default


def lookup_member(uid, accounts):
    if not uid or not uid.isdigit():
        return {"found": False, "error": "숫자가 아님"}
    if not (15 <= len(uid) <= 18):
        return {"found": False, "error": f"{len(uid)}자리(비정상)"}

    for account in accounts:
        result = _check_uid(uid, account)
        if result.get("code") == "0" and result.get("data"):
            data = result["data"][0]
            aff_code = data.get("affiliateCode", "")
            if aff_code in OUR_AFFILIATE_CODES:
                return {
                    "found": True, "error": None,
                    "month_volume": _safe_float(data.get("volMonth")),
                    "total_volume": _safe_float(data.get("totalTradingVolume")),
                    "total_commission": _safe_float(data.get("totalCommission")),
                    "deposit": _safe_float(data.get("depAmt")),
                    "account": account["name"],
                    "affiliate_code": aff_code,
                }
    return {"found": False, "error": "가입자 아님"}


# ═══════════════════════════════════════════
# 구글시트 (gspread)
# ═══════════════════════════════════════════

@st.cache_resource(show_spinner=False)
def get_worksheet():
    creds_dict = json.loads(st.secrets["GOOGLE_CREDENTIALS_JSON"])
    credentials = Credentials.from_service_account_info(creds_dict, scopes=SCOPES)
    client = gspread.authorize(credentials)
    return client.open_by_key(SHEET_ID).worksheet(SHEET_TAB)


@st.cache_data(ttl=300, show_spinner=False)
def load_ledger():
    try:
        ws = get_worksheet()
        all_values = ws.get_all_values()
        if not all_values:
            return {}, "시트가 비어있어요."
        header = [h.strip() for h in all_values[0]]
        if "UID" not in header:
            return {}, f"시트에 UID 칸이 없어요. (찾은 칸: {header})"
        uid_idx = header.index("UID")
        col_indexes = {c: header.index(c) for c in LEDGER_COLS if c in header}

        ledger = {}
        for row in all_values[1:]:
            if uid_idx >= len(row):
                continue
            uid = str(row[uid_idx]).strip()
            if not uid:
                continue
            ledger[uid] = {
                col: str(row[idx]).strip() if idx < len(row) else ""
                for col, idx in col_indexes.items()
            }
        return ledger, None
    except Exception as e:
        return {}, f"통합대장 불러오기 실패: {e}"


def build_uid_row_map(ws):
    col_values = ws.col_values(COL_UID)
    return {
        str(v).strip(): i for i, v in enumerate(col_values, start=1)
        if str(v).strip()
    }


def append_new_member(ws, uid, nickname, gubun, seed, telegram_id):
    """신규 UID: 새 행으로 추가. 구분에 따라 D/F/H 자동."""
    today = _today_str()
    room_date = today if "트레이딩룸" in gubun else ""
    ind_date = today if "지표" in gubun else ""
    excl_date = today if gubun == "제외" else ""
    # A=UID, B=닉, C=구분, D=입장일, E=시드, F=지표일, G="", H=제외일,
    # I=텔레그램, J="", K=""
    new_row = [uid, nickname, gubun, room_date, seed, ind_date, "",
               excl_date, telegram_id, "", ""]
    ws.append_row(new_row, value_input_option="USER_ENTERED")


def upgrade_existing_member(ws, uid, existing, adding_gubun,
                            nickname_input, seed_input,
                            telegram_id_input):
    """
    기존 UID: 필요한 칸만 업데이트.
    - 폼 입력값 있으면 덮어쓰기, 비었으면 기존 유지
    - 구분은 병합 규칙에 따라 계산
    - D/F: 비어있고 필요하면 오늘 날짜 자동
    Returns: (status, before_gubun, after_gubun)
      status: "upgraded" | "no_change"
    """
    existing_gubun = existing.get("구분", "")
    final_gubun = merge_gubun(existing_gubun, adding_gubun)

    col_updates = []

    # 구분 변경
    if final_gubun != existing_gubun:
        col_updates.append((COL_GUBUN, final_gubun))

    # 닉네임: 입력값 있으면 덮어쓰기
    if nickname_input.strip():
        if nickname_input.strip() != existing.get("트뷰 닉네임", "").strip():
            col_updates.append((COL_NICK, nickname_input.strip()))

    # 시드: 입력값 있으면 덮어쓰기
    if seed_input.strip():
        if seed_input.strip() != existing.get("입장시드", "").strip():
            col_updates.append((COL_SEED, seed_input.strip()))

    # 텔레그램 아이디: 입력값 있으면 덮어쓰기
    if telegram_id_input.strip():
        if telegram_id_input.strip() != existing.get("텔레그램 아이디", "").strip():
            col_updates.append((COL_TELEGRAM_ID, telegram_id_input.strip()))

    # 날짜 자동: 비어있을 때만
    today = _today_str()
    if "트레이딩룸" in final_gubun and not existing.get("트레이딩룸 입장일", "").strip():
        col_updates.append((COL_ROOM_DATE, today))
    if "지표" in final_gubun and not existing.get("지표 지급날짜", "").strip():
        col_updates.append((COL_IND_DATE, today))

    if not col_updates:
        return "no_change", existing_gubun, final_gubun

    # 시트 반영
    uid_to_row = build_uid_row_map(ws)
    row = uid_to_row.get(str(uid))
    if row is None:
        raise RuntimeError(f"시트에서 UID {uid} 행을 찾지 못함 (이론상 불가능)")

    batch = []
    for col_idx, val in col_updates:
        cell = gspread.utils.rowcol_to_a1(row, col_idx)
        batch.append({"range": cell, "values": [[val]]})
    ws.batch_update(batch)
    return "upgraded", existing_gubun, final_gubun


def apply_edits_batch(ws, edits):
    uid_to_row = build_uid_row_map(ws)
    batch = []
    unfound = []
    for edit in edits:
        row = uid_to_row.get(str(edit["uid"]))
        if row is None:
            unfound.append(edit["uid"])
            continue
        for col_idx, val in edit["col_updates"]:
            cell = gspread.utils.rowcol_to_a1(row, col_idx)
            batch.append({"range": cell, "values": [[val]]})
    if batch:
        ws.batch_update(batch)
    return len(batch), unfound


def mark_confirmed_batch(ws, uids):
    uid_to_row = build_uid_row_map(ws)
    success, fail, updates = [], [], []
    for uid in uids:
        row = uid_to_row.get(str(uid))
        if row is None:
            fail.append(uid)
            continue
        cell = gspread.utils.rowcol_to_a1(row, COL_CONFIRMED)
        updates.append({"range": cell, "values": [["확인"]]})
        success.append(uid)
    if updates:
        ws.batch_update(updates)
    return success, fail


def scan_duplicates(ws):
    """시트 훑어서 UID 중복된 것 찾아 반환. [{uid, rows:[(sheet_row, gubun, nick), ...]}]"""
    all_values = ws.get_all_values()
    if not all_values:
        return []
    header = [h.strip() for h in all_values[0]]
    try:
        uid_idx = header.index("UID")
        gubun_idx = header.index("구분")
        nick_idx = header.index("트뷰 닉네임")
    except ValueError:
        return []

    seen = {}
    for i, row in enumerate(all_values[1:], start=2):
        if uid_idx >= len(row):
            continue
        uid = str(row[uid_idx]).strip()
        if not uid:
            continue
        gubun = str(row[gubun_idx]).strip() if gubun_idx < len(row) else ""
        nick = str(row[nick_idx]).strip() if nick_idx < len(row) else ""
        seen.setdefault(uid, []).append(
            {"sheet_row": i, "구분": gubun, "닉네임": nick}
        )

    return [
        {"uid": uid, "rows": rows}
        for uid, rows in seen.items() if len(rows) > 1
    ]


def _save_last_30d_chunk(ws, matched_map, uid_to_row, now_str):
    """매칭된 UID들의 최근 30일 거래량·갱신일시 배치 저장."""
    updates = []
    for uid, data in matched_map.items():
        row = uid_to_row.get(uid)
        if row is None:
            continue
        vol = data["vol"] if isinstance(data, dict) else data
        vol_cell = gspread.utils.rowcol_to_a1(row, COL_LAST_30D_VOL)
        upd_cell = gspread.utils.rowcol_to_a1(row, COL_LAST_30D_UPDATED)
        updates.append({"range": vol_cell, "values": [[f"{vol:.2f}"]]})
        updates.append({"range": upd_cell, "values": [[now_str]]})
    if updates:
        ws.batch_update(updates)


def _save_deposit_chunk(ws, matched_map, uid_to_row):
    """매칭된 UID들의 누적 입금액을 L열에 배치 저장."""
    updates = []
    for uid, dep in matched_map.items():
        row = uid_to_row.get(uid)
        if row is None:
            continue
        dep_cell = gspread.utils.rowcol_to_a1(row, COL_DEPOSIT)
        updates.append({"range": dep_cell, "values": [[f"{dep:.2f}"]]})
    if updates:
        ws.batch_update(updates)


def _write_deposit_distribution(ws, deposits, uid_to_row):
    """L열 하단에 누적 입금액 분포 기입."""
    buckets = [
        1_000_000, 500_000, 300_000, 200_000, 100_000,
        70_000, 50_000, 30_000, 20_000, 15_000,
        10_000, 7_000, 5_000, 3_000, 2_000,
        1_000, 500, 300, 100,
    ]
    now_str = datetime.now(KST).strftime("%Y-%m-%d %H:%M")
    non_zero = [d for d in deposits if d > 0]
    zero_cnt = sum(1 for d in deposits if d == 0)

    lines = [
        "━━━━━━━━━━━━━━━━━",
        f"누적 입금액 분포 ({len(deposits)}명)",
        f"갱신: {now_str}",
        "━━━━━━━━━━━━━━━━━",
    ]
    for b in buckets:
        cnt = sum(1 for d in deposits if d >= b)
        lines.append(f"${b:,} 이상: {cnt}명")
    lines.append(f"$0 초과: {len(non_zero)}명")
    lines.append(f"$0 (미입금): {zero_cnt}명")

    max_data_row = max(uid_to_row.values()) if uid_to_row else 1
    start_row = max_data_row + 5

    # 기존 분포 영역 지우기 (여유있게)
    try:
        ws.batch_clear([f"L{start_row}:L{start_row + 40}"])
    except Exception:
        pass

    updates = []
    for i, line in enumerate(lines):
        cell = f"L{start_row + i}"
        updates.append({"range": cell, "values": [[line]]})
    if updates:
        ws.batch_update(updates)


def _highlight_deposit_cells(ws, matched_map, uid_to_row,
                             threshold=DEPOSIT_HIGHLIGHT_THRESHOLD):
    """
    L열 값이 threshold 이상인 셀을 노란색으로 하이라이트.
    매 호출마다 L열 전체 배경색을 먼저 초기화 → 임계값 넘긴 셀만 색칠.
    """
    if not uid_to_row:
        return 0
    sheet_id = ws.id
    max_row = max(uid_to_row.values())

    requests_body = []
    # 1. L열 전체 (데이터 영역 + 분포 여유 공간) 배경색 초기화
    requests_body.append({
        "repeatCell": {
            "range": {
                "sheetId": sheet_id,
                "startRowIndex": 1,  # 2행부터 (헤더 제외)
                "endRowIndex": max_row + 50,  # 분포 영역까지 포함 여유있게
                "startColumnIndex": 11,  # L열 (0-based)
                "endColumnIndex": 12,
            },
            "cell": {
                "userEnteredFormat": {
                    "backgroundColor": {"red": 1.0, "green": 1.0, "blue": 1.0}
                }
            },
            "fields": "userEnteredFormat.backgroundColor"
        }
    })

    # 2. threshold 넘긴 셀만 노랑 하이라이트
    highlighted = 0
    for uid, dep in matched_map.items():
        if dep < threshold:
            continue
        row = uid_to_row.get(uid)
        if row is None:
            continue
        requests_body.append({
            "repeatCell": {
                "range": {
                    "sheetId": sheet_id,
                    "startRowIndex": row - 1,
                    "endRowIndex": row,
                    "startColumnIndex": 11,
                    "endColumnIndex": 12,
                },
                "cell": {
                    "userEnteredFormat": {
                        "backgroundColor": {"red": 1.0, "green": 0.95, "blue": 0.6}
                    }
                },
                "fields": "userEnteredFormat.backgroundColor"
            }
        })
        highlighted += 1

    if requests_body:
        ws.spreadsheet.batch_update({"requests": requests_body})
    return highlighted


def scan_last_30d_volumes(accounts, target_uids, ws, chunk_pages=100,
                          progress_bar=None, status_area=None):
    """
    전체 회원 스캔 후 target_uids 매칭 → 시트 J/K열 저장 (최근 30일 거래량).
    페이지 청크마다 즉시 저장 (안전장치).
    """
    import time as _time
    now_str = datetime.now(KST).strftime("%Y. %m. %d %H:%M")
    uid_to_row = build_uid_row_map(ws)

    # 각 계정별 총 페이지 수 파악 (page=1 호출)
    account_pages = []
    for acc in accounts:
        first = call_invitee_list_page(acc, page=1, limit=100, periodType="last_30d")
        if first.get("code") != "0":
            if status_area:
                status_area.warning(
                    f"{acc['name']} 첫 페이지 호출 실패: {first.get('msg')}"
                )
            account_pages.append((acc, 0, None))
            continue
        total = int(first.get("totalPage", 1))
        account_pages.append((acc, total, first))

    total_pages_all = sum(p for _, p, _ in account_pages)
    if total_pages_all == 0:
        return {"matched": 0, "pages_done": 0, "failed_pages": []}

    matched_map = {}      # uid -> volume
    pending = {}
    failed_pages = []
    pages_done = 0
    start = _time.time()

    for acc, total, first in account_pages:
        if total == 0:
            continue

        pages_to_iter = [(1, first)]
        for page in range(2, total + 1):
            pages_to_iter.append((page, None))

        for page_num, cached_resp in pages_to_iter:
            resp = cached_resp if cached_resp is not None else \
                call_invitee_list_page(acc, page=page_num, limit=100, periodType="last_30d")

            if resp.get("code") == "0":
                for r in resp.get("data", []):
                    uid = str(r.get("uid", "")).strip()
                    if uid in target_uids:
                        vol = _safe_float(r.get("totalVol"))
                        matched_map[uid] = vol
                        pending[uid] = vol
            else:
                failed_pages.append((acc["name"], page_num))

            pages_done += 1

            if pages_done % 5 == 0 or pages_done == total_pages_all:
                pct = pages_done / total_pages_all
                elapsed = _time.time() - start
                eta = (elapsed / pct - elapsed) if pct > 0 else 0
                msg = (f"📡 {acc['name']} · 페이지 {pages_done}/{total_pages_all} "
                       f"· 매칭 {len(matched_map)}명 "
                       f"· 경과 {int(elapsed)}초 · 남음 약 {int(eta)}초")
                if progress_bar is not None:
                    progress_bar.progress(pct, text=msg)
                if status_area is not None:
                    status_area.markdown(msg)

            if pages_done % chunk_pages == 0 and pending:
                try:
                    _save_last_30d_chunk(ws, pending, uid_to_row, now_str)
                    pending = {}
                except Exception as e:
                    if status_area:
                        status_area.warning(f"중간 저장 실패 (재시도 예정): {e}")

            _time.sleep(0.05)

    if pending:
        _save_last_30d_chunk(ws, pending, uid_to_row, now_str)

    return {
        "matched": len(matched_map),
        "pages_done": pages_done,
        "failed_pages": failed_pages,
        "updated_at": now_str,
    }


def scan_ohayo_wallets_30d(wallets, ws, progress_bar=None, status_area=None):
    """
    오하요 지갑 리스트의 최근 30일 거래량을 사내 서버에서 1건씩 조회해
    J열(최근 30일 거래량) + K열(갱신일시)에 저장.
    실패/no_volume/not_registered는 J열을 건드리지 않음.
    """
    import time as _time
    if not wallets:
        return {"matched": 0, "failed": 0, "skipped": 0, "errors": []}

    now_str = datetime.now(KST).strftime("%Y. %m. %d %H:%M")
    uid_to_row = build_uid_row_map(ws)

    matched = 0
    failed = 0
    skipped = 0
    errors = []
    total = len(wallets)
    start = _time.time()
    pending = {}

    for i, w in enumerate(wallets, start=1):
        try:
            res = lookup_ohayo_wallet_volume(w)
        except Exception as e:
            failed += 1
            errors.append((w, f"예외: {e}"))
            res = None

        if res is not None:
            s = res.get("status")
            if s in ("ok", "ok_partial") and res.get("volume30") is not None:
                pending[w] = res["volume30"]
                matched += 1
            elif s in ("not_registered", "ambiguous", "not_in_list", "no_volume"):
                skipped += 1
            else:
                # timeout, bad_gateway, calculating, error
                failed += 1
                errors.append((w, s))

        if i % 5 == 0 or i == total:
            elapsed = _time.time() - start
            eta = (elapsed / i * total - elapsed) if i > 0 else 0
            msg = (f"🟣 오하요 · {i}/{total} "
                   f"· 매칭 {matched}명 · 건너뜀 {skipped} · 실패 {failed} "
                   f"· 경과 {int(elapsed)}초 · 남음 약 {int(eta)}초")
            if progress_bar is not None:
                progress_bar.progress(i / total, text=msg)
            if status_area is not None:
                status_area.markdown(msg)

        if len(pending) >= 10:
            try:
                _save_last_30d_chunk(ws, pending, uid_to_row, now_str)
                pending = {}
            except Exception as e:
                if status_area:
                    status_area.warning(f"중간 저장 실패 (재시도 예정): {e}")

        _time.sleep(0.05)

    if pending:
        try:
            _save_last_30d_chunk(ws, pending, uid_to_row, now_str)
        except Exception as e:
            if status_area:
                status_area.warning(f"마지막 저장 실패: {e}")

    return {"matched": matched, "failed": failed, "skipped": skipped, "errors": errors}


def scan_total_deposits(accounts, target_uids, ws, chunk_pages=100,
                        progress_bar=None, status_area=None):
    """
    전체 회원 스캔 후 target_uids 매칭 → L열에 누적 입금액 저장 (periodType=total).
    스캔 끝나면 L열 하단에 분포 기입.
    """
    import time as _time
    uid_to_row = build_uid_row_map(ws)

    account_pages = []
    for acc in accounts:
        first = call_invitee_list_page(acc, page=1, limit=100, periodType="total")
        if first.get("code") != "0":
            if status_area:
                status_area.warning(
                    f"{acc['name']} 첫 페이지 호출 실패: {first.get('msg')}"
                )
            account_pages.append((acc, 0, None))
            continue
        total = int(first.get("totalPage", 1))
        account_pages.append((acc, total, first))

    total_pages_all = sum(p for _, p, _ in account_pages)
    if total_pages_all == 0:
        return {"matched": 0, "pages_done": 0, "failed_pages": []}

    matched_map = {}      # uid -> depAmt
    pending = {}
    failed_pages = []
    pages_done = 0
    start = _time.time()

    for acc, total, first in account_pages:
        if total == 0:
            continue

        pages_to_iter = [(1, first)]
        for page in range(2, total + 1):
            pages_to_iter.append((page, None))

        for page_num, cached_resp in pages_to_iter:
            resp = cached_resp if cached_resp is not None else \
                call_invitee_list_page(acc, page=page_num, limit=100, periodType="total")

            if resp.get("code") == "0":
                for r in resp.get("data", []):
                    uid = str(r.get("uid", "")).strip()
                    if uid in target_uids:
                        dep = _safe_float(r.get("depAmt"))
                        matched_map[uid] = dep
                        pending[uid] = dep
            else:
                failed_pages.append((acc["name"], page_num))

            pages_done += 1

            if pages_done % 5 == 0 or pages_done == total_pages_all:
                pct = pages_done / total_pages_all
                elapsed = _time.time() - start
                eta = (elapsed / pct - elapsed) if pct > 0 else 0
                msg = (f"💰 {acc['name']} · 페이지 {pages_done}/{total_pages_all} "
                       f"· 매칭 {len(matched_map)}명 "
                       f"· 경과 {int(elapsed)}초 · 남음 약 {int(eta)}초")
                if progress_bar is not None:
                    progress_bar.progress(pct, text=msg)
                if status_area is not None:
                    status_area.markdown(msg)

            if pages_done % chunk_pages == 0 and pending:
                try:
                    _save_deposit_chunk(ws, pending, uid_to_row)
                    pending = {}
                except Exception as e:
                    if status_area:
                        status_area.warning(f"중간 저장 실패 (재시도 예정): {e}")

            _time.sleep(0.05)

    if pending:
        _save_deposit_chunk(ws, pending, uid_to_row)

    # 분포 기입
    try:
        all_deposits = list(matched_map.values())
        _write_deposit_distribution(ws, all_deposits, uid_to_row)
    except Exception as e:
        if status_area:
            status_area.warning(f"분포 기입 실패: {e}")

    # 임계값 이상 셀 하이라이트
    highlighted = 0
    try:
        highlighted = _highlight_deposit_cells(ws, matched_map, uid_to_row)
    except Exception as e:
        if status_area:
            status_area.warning(f"하이라이트 실패: {e}")

    return {
        "matched": len(matched_map),
        "pages_done": pages_done,
        "failed_pages": failed_pages,
        "highlighted": highlighted,
    }


def parse_ledger_date(s):
    """시트 날짜 문자열을 date로 파싱. 실패시 None."""
    import re
    s = str(s).strip()
    if not s or s == "-":
        return None
    m = re.match(r'(\d{4})\D+(\d{1,2})\D+(\d{1,2})', s)
    if not m:
        return None
    try:
        return datetime(int(m.group(1)), int(m.group(2)), int(m.group(3))).date()
    except ValueError:
        return None


def aggregate_flow(dates_in, period="week"):
    """
    유입 date 리스트 → 기간별 집계 rows.
    period: 'week' (월요일 시작) | 'month'
    """
    from datetime import timedelta as _td
    if not dates_in:
        return []

    min_date = min(dates_in)
    today = datetime.now(KST).date()
    max_date = max(today, max(dates_in))

    def bucket(d):
        if period == "week":
            return d - _td(days=d.weekday())
        return d.replace(day=1)

    def next_bucket(b):
        if period == "week":
            return b + _td(days=7)
        if b.month == 12:
            return b.replace(year=b.year + 1, month=1)
        return b.replace(month=b.month + 1)

    in_counts = {}
    for d in dates_in:
        b = bucket(d)
        in_counts[b] = in_counts.get(b, 0) + 1

    def rate(cur, prev):
        if prev is None or prev == 0:
            return "-"
        pct = (cur - prev) / prev * 100
        sign = "+" if pct > 0 else ""
        return f"{sign}{pct:.0f}%"

    rows = []
    b = bucket(min_date)
    end = bucket(max_date)
    prev_i = None
    while b <= end:
        i = in_counts.get(b, 0)
        label = b.strftime("%Y-%m-%d") if period == "week" else b.strftime("%Y-%m")
        rows.append({
            "기간": label,
            "유입": i,
            "유입 변동률": rate(i, prev_i),
        })
        prev_i = i
        b = next_bucket(b)
    return rows


# ═══════════════════════════════════════════
# 하이퍼리퀴드 (오하요) 지갑 조회
# ═══════════════════════════════════════════

HYPERLIQUID_API_URL = "https://api.hyperliquid.xyz/info"


def _is_valid_evm_address(addr):
    """0x로 시작하는 42자 (0x + 16진수 40자리) EVM 주소 검증."""
    import re
    if not isinstance(addr, str):
        return False
    return bool(re.match(r'^0x[0-9a-fA-F]{40}$', addr.strip()))


def _hl_post(body):
    """하이퍼리퀴드 info 엔드포인트 POST. 타임아웃 10초.
    네트워크 오류·타임아웃·non-200·JSON 디코딩 실패 모두 None 반환."""
    try:
        res = requests.post(
            HYPERLIQUID_API_URL,
            json=body,
            headers={"Content-Type": "application/json"},
            timeout=10,
        )
    except (requests.exceptions.Timeout,
            requests.exceptions.ConnectionError,
            requests.exceptions.RequestException,
            Exception):
        return None
    if res.status_code != 200:
        return None
    try:
        return res.json()
    except (ValueError, Exception):
        return None


def _hl_parse_portfolio(data):
    """
    portfolio 응답에서 month vlm / allTime vlm / 계정 가치 추출.
    응답은 [["day", {...}], ["week", {...}], ["month", {...}], ["allTime", {...}]] 형태.
    각 항목에 vlm (문자열) 과 accountValueHistory ([[ts, value], ...]) 있음.
    실패 시 각 필드가 None (조회 실패 표시용).
    """
    result = {
        "month_vlm": None,
        "all_time_vlm": None,
        "account_value": None,
    }
    if not isinstance(data, list):
        return result

    def _to_float_or_none(v):
        try:
            f = float(v)
        except (ValueError, TypeError):
            return None
        # NaN / inf 걸러내기
        if f != f or f == float("inf") or f == float("-inf"):
            return None
        return f

    periods = {}
    for item in data:
        if isinstance(item, list) and len(item) == 2:
            periods[item[0]] = item[1]

    month = periods.get("month")
    if isinstance(month, dict):
        result["month_vlm"] = _to_float_or_none(month.get("vlm"))

    alltime = periods.get("allTime")
    if isinstance(alltime, dict):
        result["all_time_vlm"] = _to_float_or_none(alltime.get("vlm"))

    # 계정 가치: allTime 우선, 없으면 month/week/day의 accountValueHistory 마지막 값
    for key in ("allTime", "month", "week", "day"):
        p = periods.get(key)
        if isinstance(p, dict):
            hist = p.get("accountValueHistory")
            if isinstance(hist, list) and hist:
                last = hist[-1]
                if isinstance(last, list) and len(last) == 2:
                    av = _to_float_or_none(last[1])
                    if av is not None:
                        result["account_value"] = av
                        break
    return result


def _hl_parse_last_fill_time(data):
    """
    userFills 응답에서 time 필드의 최댓값 반환 (밀리초).
    응답은 체결 리스트. 비어있으면 None (= 거래 없음).
    실패(= data가 리스트가 아님)면 "error" sentinel 반환.
    """
    if data is None:
        return "error"
    if not isinstance(data, list):
        return "error"
    if not data:
        return None
    max_time = None
    for fill in data:
        if isinstance(fill, dict):
            t = fill.get("time")
            if isinstance(t, (int, float)):
                if max_time is None or t > max_time:
                    max_time = t
    return max_time


def lookup_hyperliquid(wallet):
    """
    지갑 조회. portfolio + userFills 각각 호출, 부분 실패 허용.
    Returns dict:
      month_vlm, all_time_vlm, account_value: float|None (None = 조회 실패)
      last_fill_ts: int|None|"error" (None = 체결 없음, "error" = 실패)
      portfolio_ok, fills_ok: bool
    """
    wallet = wallet.strip().lower()

    portfolio_resp = _hl_post({"type": "portfolio", "user": wallet})
    fills_resp = _hl_post({"type": "userFills", "user": wallet})

    if portfolio_resp is not None:
        parsed = _hl_parse_portfolio(portfolio_resp)
        portfolio_ok = True
    else:
        parsed = {"month_vlm": None, "all_time_vlm": None, "account_value": None}
        portfolio_ok = False

    last_ts = _hl_parse_last_fill_time(fills_resp)
    fills_ok = last_ts != "error"

    return {
        "month_vlm": parsed["month_vlm"],
        "all_time_vlm": parsed["all_time_vlm"],
        "account_value": parsed["account_value"],
        "last_fill_ts": last_ts,
        "portfolio_ok": portfolio_ok,
        "fills_ok": fills_ok,
    }


# ═══════════════════════════════════════════
# 오하요 (불장단타왕) 지갑 거래량 조회 — 사내 서버 경유
# ═══════════════════════════════════════════

OHAYO_WALLET_VOLUME_URL = "https://www.buldan.xyz/api/admin/ohayo-wallet-volume"


def lookup_ohayo_wallet_volume(wallet):
    """
    사내 서버로 오하요 지갑의 최근 30일 거래량 조회.
    Returns dict:
      status: "ok" | "ok_partial" | "no_volume" | "not_registered"
              | "ambiguous" | "not_in_list" | "calculating"
              | "timeout" | "bad_gateway" | "error"
      volume30, trade_count, last_trade_at, period_to: 응답값 (실패 시 None)
      volume_status: "ready" | "partial" | ... | None  (서버 응답의 volumeStatus)
      elapsed_sec: float  (실제 요청에 걸린 시간)
      message: str
    """
    import time as _time
    out = {
        "status": "error",
        "volume30": None,
        "trade_count": None,
        "last_trade_at": None,
        "period_to": None,
        "volume_status": None,
        "elapsed_sec": 0.0,
        "message": "",
    }

    try:
        key = st.secrets["REPORT_KEY"]
    except Exception:
        out["message"] = "REPORT_KEY 미설정"
        return out

    start = _time.time()
    try:
        res = requests.post(
            OHAYO_WALLET_VOLUME_URL,
            json={"wallet": wallet.strip()},
            headers={
                "Content-Type": "application/json",
                "X-Report-Key": key,
            },
            timeout=90,
        )
    except requests.exceptions.Timeout:
        out["status"] = "timeout"
        out["elapsed_sec"] = _time.time() - start
        return out
    except (requests.exceptions.ConnectionError,
            requests.exceptions.RequestException,
            Exception):
        out["elapsed_sec"] = _time.time() - start
        return out  # status=error

    out["elapsed_sec"] = _time.time() - start

    if res.status_code == 502:
        out["status"] = "bad_gateway"
        return out
    if res.status_code == 503:
        out["status"] = "calculating"
        return out
    if res.status_code != 200:
        return out  # status=error

    try:
        data = res.json()
    except (ValueError, Exception):
        return out

    if not isinstance(data, dict):
        return out

    # period.to 추출
    period = data.get("period")
    if isinstance(period, dict):
        pt = period.get("to")
        if isinstance(pt, (str, int, float)):
            out["period_to"] = pt

    # volumeStatus 추출
    vs = data.get("volumeStatus")
    if isinstance(vs, str):
        out["volume_status"] = vs

    # registered=false → 우리 코드 가입 아님
    if data.get("registered") is False:
        out["status"] = "not_registered"
        return out

    matched = data.get("matched")
    if matched == "ambiguous":
        out["status"] = "ambiguous"
        return out
    if matched == "not_in_list":
        out["status"] = "not_in_list"
        return out
    if matched == "ok":
        # volume30
        v = data.get("volume30")
        try:
            vf = float(v) if v is not None else None
            if vf is not None and (vf != vf or vf == float("inf") or vf == float("-inf")):
                vf = None
            out["volume30"] = vf
        except (ValueError, TypeError):
            out["volume30"] = None
        # trade_count
        tc = data.get("tradeCount")
        try:
            out["trade_count"] = int(tc) if tc is not None else None
        except (ValueError, TypeError):
            out["trade_count"] = None
        # last_trade_at
        lt = data.get("lastTradeAt")
        if isinstance(lt, (int, float)):
            out["last_trade_at"] = lt
        elif isinstance(lt, str):
            out["last_trade_at"] = lt

        # 상태 결정
        if out["volume30"] is None:
            # 거래량만 못 받은 상태 (null 응답)
            out["status"] = "no_volume"
        elif out["volume_status"] and out["volume_status"] != "ready":
            out["status"] = "ok_partial"
        else:
            out["status"] = "ok"
        return out

    return out


# ═══════════════════════════════════════════
# 메인
# ═══════════════════════════════════════════

st.set_page_config(page_title="거래량 관리", page_icon="📊", layout="wide")

if not check_password():
    st.stop()

st.title("📊 트레이딩룸 거래량 현황")
st.caption(f"기준: {PERIOD_LABEL} 거래량 ${VOLUME_THRESHOLD:,} 이상")

accounts = load_accounts()
if not accounts:
    st.error("OKX 계정 정보가 아직 설정되지 않았어요. Settings → Secrets 확인")
    st.stop()

ledger, ledger_err = load_ledger()
col_info, col_btn = st.columns([5, 1])
with col_info:
    if ledger_err:
        st.warning(f"⚠️ 통합 관리대장: {ledger_err}")
    else:
        st.success(f"📒 통합 관리대장 연결됨 — {len(ledger)}명 (5분 캐시)")
with col_btn:
    if st.button("🔄 대장 새로고침"):
        load_ledger.clear()
        st.rerun()

# ─── 📡 최근 30일 거래량 스캔 ───
# 스캔 대상: 통합대장에서 트레이딩룸 관련 UID만 매칭
_today_ymd = _today_str()
_scan_all_members = {
    uid for uid, info in ledger.items()
    if info.get("구분") in ("트레이딩룸+지표", "트레이딩룸만")
}
# OKX UID (숫자) vs 오하요 지갑 (0x로 시작) 분리
scan_target_uids = {u for u in _scan_all_members if not u.startswith("0x")}
scan_target_wallets = {u for u in _scan_all_members if u.startswith("0x")}
_updated_dates = [
    info.get("갱신일시", "").split(" ")[0]
    for uid, info in ledger.items()
    if uid in _scan_all_members and info.get("갱신일시", "").strip()
]
_scanned_today = sum(1 for d in _updated_dates if d == _today_ymd)
_last_updates = sorted([d for d in _updated_dates if d], reverse=True)
_last_scan = _last_updates[0] if _last_updates else "없음"

with st.expander(f"📡 최근 30일 거래량 스캔 — 마지막 갱신: {_last_scan} "
                 f"(오늘 갱신 {_scanned_today}/{len(_scan_all_members)})"):
    st.caption(
        f"트레이딩룸 회원 **{len(_scan_all_members)}명** "
        f"(OKX {len(scan_target_uids)} + 오하요 {len(scan_target_wallets)})의 "
        f"최근 30일 거래량을 각 거래소에서 전체 스캔해서 시트 J열/K열에 저장합니다. "
        f"OKX 쪽 7~13분 + 오하요 쪽 지갑당 1~2초. "
        f"중간에 끊겨도 그때까지 데이터는 남습니다. 진행 중에는 이 창을 닫지 마세요."
    )

    if st.button("🔄 지금 스캔", type="primary", key="scan_btn"):
        if not _scan_all_members:
            st.warning("트레이딩룸 회원이 없어 스캔할 대상이 없어요.")
        else:
            try:
                ws = get_worksheet()
                okx_result = {"matched": 0, "pages_done": 0, "failed_pages": []}
                ohayo_result = {"matched": 0, "failed": 0, "skipped": 0, "errors": []}

                # 1) OKX 스캔
                if scan_target_uids:
                    st.markdown("**[1/2] OKX 스캔**")
                    progress_bar = st.progress(0.0, text="OKX 준비 중...")
                    status_area = st.empty()
                    okx_result = scan_last_30d_volumes(
                        accounts, scan_target_uids, ws,
                        chunk_pages=100,
                        progress_bar=progress_bar,
                        status_area=status_area,
                    )
                    progress_bar.progress(1.0, text="✅ OKX 스캔 완료")

                # 2) 오하요 스캔
                if scan_target_wallets:
                    st.markdown("**[2/2] 오하요 스캔**")
                    progress_bar2 = st.progress(0.0, text="오하요 준비 중...")
                    status_area2 = st.empty()
                    ohayo_result = scan_ohayo_wallets_30d(
                        sorted(scan_target_wallets), ws,
                        progress_bar=progress_bar2,
                        status_area=status_area2,
                    )
                    progress_bar2.progress(1.0, text="✅ 오하요 스캔 완료")

                load_ledger.clear()
                st.success(
                    f"✅ 스캔 완료 · "
                    f"OKX {okx_result['matched']}명 / 오하요 {ohayo_result['matched']}명 저장"
                )
                if okx_result.get("failed_pages"):
                    fp = okx_result["failed_pages"]
                    st.warning(
                        f"OKX 실패한 페이지: {fp[:20]}..." if len(fp) > 20
                        else f"OKX 실패한 페이지: {fp}"
                    )
                    st.caption("실패 페이지가 있으면 다시 스캔하면 이어서 채워집니다.")
                if ohayo_result.get("failed"):
                    st.warning(
                        f"오하요 실패 {ohayo_result['failed']}개 / 건너뜀 {ohayo_result['skipped']}개 "
                        f"(건너뜀은 미가입·30일 목록에 없음 등 정상 케이스)"
                    )
                    if ohayo_result.get("errors"):
                        err_preview = ohayo_result["errors"][:10]
                        st.caption(f"실패 예: {err_preview}")
            except Exception as e:
                st.error(f"스캔 실패: {e}")


# ─── 💰 누적 입금액 스캔 ───
_deposit_values = [
    info.get("누적 입금액", "").strip()
    for uid, info in ledger.items()
    if uid in scan_target_uids
]
_deposit_filled = sum(1 for v in _deposit_values if v and v != "0" and v != "0.00")
with st.expander(f"💰 누적 입금액 스캔 (periodType=total) — L열 채워짐: {_deposit_filled}/{len(scan_target_uids)}"):
    st.caption(
        f"트레이딩룸 **OKX 회원 {len(scan_target_uids)}명**의 **전체 누적 입금액**을 "
        f"OKX에서 전체 스캔해서 시트 L열에 저장합니다. (오하요 회원은 대상에서 제외) "
        f"7~13분 정도 걸리며, 100페이지마다 즉시 저장. 끝나면 L열 하단에 분포 자동 기입. "
        f"**${DEPOSIT_HIGHLIGHT_THRESHOLD:,} 이상인 회원은 L열 셀이 노란색으로 자동 하이라이트됩니다.** "
        f"자주 돌릴 필요 없고 주 2회 정도로 충분함."
    )

    if st.button("💰 지금 스캔 (누적 입금액)", type="primary", key="scan_deposit_btn"):
        if not scan_target_uids:
            st.warning("트레이딩룸 회원이 없어 스캔할 대상이 없어요.")
        else:
            try:
                ws = get_worksheet()
                progress_bar2 = st.progress(0.0, text="준비 중...")
                status_area2 = st.empty()

                result = scan_total_deposits(
                    accounts, scan_target_uids, ws,
                    chunk_pages=100,
                    progress_bar=progress_bar2,
                    status_area=status_area2,
                )

                progress_bar2.progress(1.0, text="✅ 스캔 완료")
                load_ledger.clear()
                st.success(
                    f"✅ 누적 입금액 스캔 완료 · 매칭 {result['matched']}명 저장 · "
                    f"페이지 {result['pages_done']}개 처리 · "
                    f"실패 페이지 {len(result['failed_pages'])}개 · "
                    f"${DEPOSIT_HIGHLIGHT_THRESHOLD:,} 이상 하이라이트 {result.get('highlighted', 0)}명"
                )
                if result["failed_pages"]:
                    st.warning(
                        f"실패한 페이지: {result['failed_pages'][:20]}..."
                        if len(result["failed_pages"]) > 20
                        else f"실패한 페이지: {result['failed_pages']}"
                    )
                    st.caption("실패 페이지가 있으면 다시 스캔하면 이어서 채워집니다.")
                st.info("L열 하단에 분포 기입됨. 시트 열어서 확인하고 커트라인 정하기.")
            except Exception as e:
                st.error(f"스캔 실패: {e}")


# ─── 📊 트레이딩룸 유입 추이 ───
with st.expander("📊 트레이딩룸 유입 추이"):
    st.caption(
        "통합대장의 D열(트레이딩룸 입장일)로 주별·월별 유입 집계. "
        "대상: 구분이 '트레이딩룸+지표', '트레이딩룸만', '제외'인 회원."
    )

    _entry_dates = []
    _fail_entry = 0
    for _uid, _info in ledger.items():
        if _info.get("구분") not in ("트레이딩룸+지표", "트레이딩룸만", "제외"):
            continue
        _d = _info.get("트레이딩룸 입장일", "")
        if _d and _d != "-":
            _parsed = parse_ledger_date(_d)
            if _parsed:
                _entry_dates.append(_parsed)
            else:
                _fail_entry += 1

    if _fail_entry:
        st.warning(f"⚠️ 입장일 파싱 실패: {_fail_entry}건 (집계에서 제외됨)")

    tab_week, tab_month = st.tabs(["📅 주별 (월요일 시작)", "📆 월별"])
    with tab_week:
        _rows_w = aggregate_flow(_entry_dates, period="week")
        if _rows_w:
            _rows_w.reverse()  # 최근이 위
            st.dataframe(pd.DataFrame(_rows_w), use_container_width=True, hide_index=True)
        else:
            st.info("집계할 데이터가 없어요.")
    with tab_month:
        _rows_m = aggregate_flow(_entry_dates, period="month")
        if _rows_m:
            _rows_m.reverse()
            st.dataframe(pd.DataFrame(_rows_m), use_container_width=True, hide_index=True)
        else:
            st.info("집계할 데이터가 없어요.")


# ─── 신규 멤버 추가 / 업그레이드 ───
with st.expander("➕ 신규 멤버 추가하기 / 기존 멤버 업그레이드"):
    with st.form("add_member_form", clear_on_submit=True):
        st.caption(
            "이미 있는 UID면 자동으로 정보가 병합/업그레이드됩니다. "
            "(예: 지표만 → 트레이딩룸만 체크 → 트레이딩룸+지표로 업그레이드)"
        )
        nm_uid = st.text_input("UID *")
        nm_telegram = st.text_input("텔레그램 아이디 * (예: @kimtrader)")
        nm_gubun = st.selectbox("구분 *", GUBUN_OPTIONS)
        nm_seed = st.text_input("입장시드 (트레이딩룸 관련일 때만)")
        nm_nick = st.text_input("트뷰 닉네임")
        submitted = st.form_submit_button("✅ 통합대장에 반영", type="primary")

    if submitted:
        uid_clean = nm_uid.strip()
        telegram_clean = nm_telegram.strip()
        if not uid_clean:
            st.error("UID를 입력하세요.")
        elif not uid_clean.isdigit():
            st.error("UID는 숫자만 가능해요.")
        elif not (15 <= len(uid_clean) <= 18):
            st.error(f"UID는 15~18자리여야 해요. (현재 {len(uid_clean)}자리)")
        elif not telegram_clean:
            st.error("텔레그램 아이디를 입력하세요.")
        else:
            try:
                ws = get_worksheet()
                if uid_clean in ledger:
                    existing = ledger[uid_clean]
                    existing_gubun = existing.get("구분", "")

                    if existing_gubun == "제외":
                        st.error(
                            f"❌ 이 UID는 현재 '제외' 상태예요. "
                            f"재등록 기능은 아직 미지원입니다. "
                            f"필요하면 시트에서 직접 정리해주세요."
                        )
                    else:
                        status, before, after = upgrade_existing_member(
                            ws, uid_clean, existing, nm_gubun,
                            nm_nick, nm_seed, nm_telegram
                        )
                        load_ledger.clear()
                        if status == "no_change":
                            st.info(
                                f"ℹ️ 이미 '{after}' 상태이고 폼에 새 정보도 없어요. "
                                f"변경사항 없음."
                            )
                        elif before == after:
                            # 구분은 그대로지만 다른 칸(닉네임/시드/텔레그램)만 갱신된 경우
                            st.success(
                                f"✅ {uid_clean} 정보 업데이트 완료 (구분: {after} 유지)"
                            )
                        else:
                            st.success(
                                f"✅ {uid_clean} 업그레이드 완료: "
                                f"**{before}** → **{after}**"
                            )
                else:
                    append_new_member(
                        ws, uid_clean, nm_nick.strip(), nm_gubun,
                        nm_seed.strip(), nm_telegram.strip()
                    )
                    load_ledger.clear()
                    st.success(
                        f"✅ 신규 등록 완료: {uid_clean} (구분: **{nm_gubun}**)"
                    )
            except Exception as e:
                st.error(f"처리 실패: {e}")

# ─── 중복 UID 스캔 ───
with st.expander("🔍 중복 UID 스캔"):
    st.caption(
        "시트에 같은 UID가 여러 행으로 흩어져 있는 경우 찾아냅니다. "
        "발견 시 시트에서 직접 정리하세요."
    )
    if st.button("스캔 시작"):
        try:
            with st.spinner("시트 훑는 중..."):
                ws = get_worksheet()
                dups = scan_duplicates(ws)
            if not dups:
                st.success("✅ 중복 UID 없음. 시트가 깨끗해요.")
            else:
                st.warning(f"⚠️ 중복 UID **{len(dups)}개** 발견")
                rows = []
                for d in dups:
                    for r in d["rows"]:
                        rows.append({
                            "UID": d["uid"],
                            "시트 행 번호": r["sheet_row"],
                            "구분": r["구분"] or "-",
                            "닉네임": r["닉네임"] or "-",
                        })
                st.dataframe(pd.DataFrame(rows), use_container_width=True,
                             hide_index=True)
                st.caption(
                    "👆 각 UID를 시트에서 검색해서 정리해주세요. "
                    "보통 두 행 중 하나만 남기고 다른 하나에서 필요한 정보를 옮기는 방식."
                )
        except Exception as e:
            st.error(f"스캔 실패: {e}")

# ─── UID 조회 ───
st.subheader("🔍 UID 조회")
st.write("확인할 UID를 한 줄에 하나씩 붙여넣으세요.")

uid_text = st.text_area("UID 목록", value="", height=200,
                        placeholder="123456789012345\n234567890123456",
                        key="uid_input")

if st.button("조회", type="primary"):
    uids = [line.strip().split(",")[0].strip()
            for line in uid_text.strip().splitlines() if line.strip()]
    if not uids:
        st.warning("UID를 한 개 이상 입력해 주세요.")
    else:
        results = []
        today_ymd = _today_str()
        progress = st.progress(0, text="조회 중...")
        for i, uid in enumerate(uids):
            res = lookup_member(uid, accounts)
            lg = ledger.get(uid, {})

            # 시트 J열의 최근 30일 거래량 (있으면), K열 갱신일시
            sheet_30d_raw = lg.get("최근 30일 거래량", "").strip()
            sheet_updated = lg.get("갱신일시", "").strip()
            has_valid_30d = False
            sheet_30d_val = None
            if sheet_30d_raw:
                try:
                    sheet_30d_val = float(sheet_30d_raw)
                    # 오늘 스캔한 값이면 판정에 사용
                    if sheet_updated.startswith(today_ymd):
                        has_valid_30d = True
                except ValueError:
                    pass

            row = {
                "트뷰 닉네임": lg.get("트뷰 닉네임") or "-",
                "UID": uid,
                "구분": lg.get("구분") or "-",
            }
            if res["found"]:
                # 판정: 시트의 오늘자 last 30d 값 우선. 없으면 "스캔 필요"
                if has_valid_30d:
                    passed = sheet_30d_val >= VOLUME_THRESHOLD
                    verdict = "달성" if passed else "미달"
                elif lg.get("구분") in ("트레이딩룸+지표", "트레이딩룸만"):
                    verdict = "스캔 필요"
                else:
                    verdict = "-"

                row.update({
                    "최근 30일 거래량": sheet_30d_val,
                    "갱신일시": sheet_updated or "-",
                    f"{PERIOD_LABEL} 거래량": res["month_volume"],
                    "기준 달성": verdict,
                    "전체기간 거래량": res["total_volume"],
                    "전체기간 커미션": res["total_commission"],
                    "누적 입금액": res["deposit"],
                })
            else:
                row.update({
                    "최근 30일 거래량": sheet_30d_val,
                    "갱신일시": sheet_updated or "-",
                    f"{PERIOD_LABEL} 거래량": None,
                    "기준 달성": res["error"],
                    "전체기간 거래량": None, "전체기간 커미션": None, "누적 입금액": None,
                })
            row.update({
                "트레이딩룸 입장일": lg.get("트레이딩룸 입장일") or "-",
                "입장시드": lg.get("입장시드") or "-",
                "지표 지급날짜": lg.get("지표 지급날짜") or "-",
                "실제 입장확인": lg.get("실제 입장확인") or "-",
                "제외일": lg.get("제외일") or "-",
                "텔레그램 아이디": lg.get("텔레그램 아이디") or "-",
            })
            results.append(row)
            progress.progress((i + 1) / len(uids), text=f"조회 중... ({i+1}/{len(uids)})")
        progress.empty()
        st.session_state["last_results"] = results


# ─── 조회 결과 ───
if st.session_state.get("last_results"):
    results = st.session_state["last_results"]
    df = pd.DataFrame(results)

    total = len(df)
    achieved = (df["기준 달성"] == "달성").sum()
    failed = (df["기준 달성"] == "미달").sum()
    need_scan = (df["기준 달성"] == "스캔 필요").sum()
    in_ledger = (df["구분"] != "-").sum()

    c1, c2, c3, c4, c5 = st.columns(5)
    c1.metric("전체", f"{total}명")
    c2.metric("기준 달성", f"{achieved}명")
    c3.metric("기준 미달", f"{failed}명")
    c4.metric("스캔 필요", f"{need_scan}명")
    c5.metric("대장 매칭", f"{in_ledger}명")

    if need_scan > 0:
        st.info(f"⚠️ {need_scan}명은 오늘 스캔된 최근 30일 거래량이 없어 판정 보류. "
                f"상단 '📡 최근 30일 거래량 스캔'을 먼저 실행하세요.")

    if failed > 0:
        with st.expander(f"📋 미달자 UID 모아보기 ({failed}명)"):
            miss = df[df["기준 달성"] == "미달"][
                ["트뷰 닉네임", "UID", "최근 30일 거래량", "트레이딩룸 입장일"]
            ].copy()
            st.code("\n".join(miss["UID"].tolist()), language=None)
            miss["최근 30일 거래량"] = miss["최근 30일 거래량"].apply(
                lambda v: f"${v:,.0f}" if v is not None else "-"
            )
            st.dataframe(miss, use_container_width=True, hide_index=True)

    money_cols = [f"{PERIOD_LABEL} 거래량", "최근 30일 거래량", "전체기간 거래량", "전체기간 커미션", "누적 입금액"]
    df_show = df.copy()
    for col in money_cols:
        df_show[col] = df_show[col].apply(lambda v: f"${v:,.0f}" if v is not None else "-")

    st.subheader("결과")
    st.dataframe(df_show, use_container_width=True, hide_index=True)

    csv = df.to_csv(index=False).encode("utf-8-sig")
    st.download_button("결과 CSV 다운로드", data=csv,
                       file_name="volume_status.csv", mime="text/csv")

    # ─── 미달자 일괄 제외 처리 ───
    st.divider()
    st.subheader("🚫 미달자 일괄 제외 처리")

    excludable = [
        r for r in results
        if r["기준 달성"] == "미달"
        and r["구분"] in ("트레이딩룸+지표", "트레이딩룸만")
    ]

    if not excludable:
        st.info("이번 조회 결과 중 제외 처리 대상 미달자가 없어요. "
                "(트레이딩룸 관련 회원 & 기준 미달인 사람만 표시)")
    else:
        st.write(f"기준 미달인 트레이딩룸 회원 **{len(excludable)}명** 발견")
        preview_df = pd.DataFrame([
            {"UID": r["UID"],
             "닉네임": r["트뷰 닉네임"],
             "구분": r["구분"],
             "최근 30일 거래량": r["최근 30일 거래량"]}
            for r in excludable
        ])
        preview_df["최근 30일 거래량"] = preview_df["최근 30일 거래량"].apply(
            lambda v: f"${v:,.0f}" if v is not None else "-"
        )
        st.dataframe(preview_df, use_container_width=True, hide_index=True)

        selected_excl = st.multiselect(
            "제외 처리할 UID 선택 (기본값: 전체)",
            options=[r["UID"] for r in excludable],
            default=[r["UID"] for r in excludable],
            key="exclude_select",
        )

        st.caption(
            "💡 구분을 '제외'로 바꾸고 H열(제외일)에 오늘 날짜를 자동 기록합니다. "
            "D/E/F 열 옛날 값은 그대로 유지 (이탈 프로파일 분석용)."
        )

        if st.button(f"🚫 선택한 {len(selected_excl)}명 '제외' 처리",
                     type="primary", key="exclude_btn"):
            if not selected_excl:
                st.warning("UID를 한 개 이상 선택하세요.")
            else:
                try:
                    ws = get_worksheet()
                    today = _today_str()
                    edits = []
                    for uid in selected_excl:
                        lg = ledger.get(uid, {})
                        col_updates = [(COL_GUBUN, "제외")]
                        if not lg.get("제외일", "").strip():
                            col_updates.append((COL_EXCLUDED, today))
                        edits.append({"uid": uid, "col_updates": col_updates})

                    cells, unfound = apply_edits_batch(ws, edits)
                    load_ledger.clear()
                    st.success(f"✅ {len(selected_excl)}명 '제외' 처리 완료")
                    if unfound:
                        st.warning(f"시트에 없는 UID: {', '.join(unfound)}")
                    st.session_state.pop("last_results", None)
                    st.rerun()
                except Exception as e:
                    st.error(f"처리 실패: {e}")

    # ─── 통합대장 편집 ───
    st.divider()
    st.subheader("✏️ 통합대장 편집")

    editable_uids = [r["UID"] for r in results if r["구분"] != "-"]

    if not editable_uids:
        st.info("이번 조회 결과 중 통합대장에 있는 UID가 없어요. "
                "신규 멤버는 위 '➕ 신규 멤버 추가하기 / 기존 멤버 업그레이드'에서 등록하세요.")
    else:
        selected_edit = st.multiselect(
            "편집할 UID 선택 (조회한 목록 중 대장에 있는 것만)",
            options=editable_uids, key="edit_select",
        )

        if selected_edit:
            edit_rows = []
            for uid in selected_edit:
                lg = ledger.get(uid, {})
                edit_rows.append({
                    "UID": uid,
                    "트뷰 닉네임": lg.get("트뷰 닉네임", ""),
                    "구분": lg.get("구분", ""),
                    "입장시드": lg.get("입장시드", ""),
                    "텔레그램 아이디": lg.get("텔레그램 아이디", ""),
                })
            edit_df_before = pd.DataFrame(edit_rows)

            sel_hash = hashlib.md5(
                "_".join(sorted(selected_edit)).encode()
            ).hexdigest()[:8]

            edited = st.data_editor(
                edit_df_before,
                column_config={
                    "UID": st.column_config.TextColumn(disabled=True),
                    "구분": st.column_config.SelectboxColumn(
                        options=GUBUN_OPTIONS, required=True
                    ),
                },
                hide_index=True,
                use_container_width=True,
                key=f"edit_table_{sel_hash}",
            )

            st.caption(
                "💡 구분을 바꾸면 관련 날짜(D/F/H)가 **비어있을 때만** 오늘 날짜로 자동 반영됩니다. "
                "이미 값이 있으면 그대로 유지."
            )

            if st.button("💾 변경사항 시트에 저장", type="primary"):
                today = _today_str()
                edits = []
                changed_uids = []

                for i in range(len(edited)):
                    uid = str(edited.iloc[i]["UID"])
                    lg = ledger.get(uid, {})
                    col_updates = []

                    orig_nick = str(edit_df_before.iloc[i]["트뷰 닉네임"]).strip()
                    new_nick = str(edited.iloc[i]["트뷰 닉네임"]).strip()
                    if new_nick != orig_nick:
                        col_updates.append((COL_NICK, new_nick))

                    orig_seed = str(edit_df_before.iloc[i]["입장시드"]).strip()
                    new_seed = str(edited.iloc[i]["입장시드"]).strip()
                    if new_seed != orig_seed:
                        col_updates.append((COL_SEED, new_seed))

                    orig_tg = str(edit_df_before.iloc[i]["텔레그램 아이디"]).strip()
                    new_tg = str(edited.iloc[i]["텔레그램 아이디"]).strip()
                    if new_tg != orig_tg:
                        col_updates.append((COL_TELEGRAM_ID, new_tg))

                    orig_gubun = str(edit_df_before.iloc[i]["구분"]).strip()
                    new_gubun = str(edited.iloc[i]["구분"]).strip()
                    if new_gubun != orig_gubun:
                        col_updates.append((COL_GUBUN, new_gubun))
                        if "트레이딩룸" in new_gubun and not lg.get("트레이딩룸 입장일", "").strip():
                            col_updates.append((COL_ROOM_DATE, today))
                        if "지표" in new_gubun and not lg.get("지표 지급날짜", "").strip():
                            col_updates.append((COL_IND_DATE, today))
                        if new_gubun == "제외" and not lg.get("제외일", "").strip():
                            col_updates.append((COL_EXCLUDED, today))

                    if col_updates:
                        edits.append({"uid": uid, "col_updates": col_updates})
                        changed_uids.append(uid)

                if not edits:
                    st.info("변경사항이 없어요.")
                else:
                    try:
                        ws = get_worksheet()
                        cells_updated, unfound = apply_edits_batch(ws, edits)
                        load_ledger.clear()
                        st.success(
                            f"✅ {len(changed_uids)}명 정보 업데이트 완료 "
                            f"(총 {cells_updated}칸 변경)"
                        )
                        if unfound:
                            st.warning(f"시트에 없는 UID: {', '.join(set(unfound))}")
                        st.session_state.pop("last_results", None)
                        st.rerun()
                    except Exception as e:
                        st.error(f"저장 실패: {e}")

    # ─── 실제 입장확인 일괄 처리 ───
    st.divider()
    st.subheader("✅ 실제 입장확인 처리")
    unconfirmed = [
        r["UID"] for r in results
        if r["구분"] != "-" and r["실제 입장확인"] in ("-", "")
    ]
    if not unconfirmed:
        st.info("이번 조회 결과 중 통합대장에 있으면서 아직 확인 안 된 UID가 없어요.")
    else:
        st.write(f"통합대장에 있지만 아직 확인 안 된 UID **{len(unconfirmed)}개**")
        selected = st.multiselect("확인 처리할 UID 선택",
                                  options=unconfirmed, default=unconfirmed,
                                  key="confirm_select")
        if st.button(f"✅ 선택한 {len(selected)}개 UID에 '확인' 표시"):
            if not selected:
                st.warning("UID를 한 개 이상 선택하세요.")
            else:
                try:
                    ws = get_worksheet()
                    ok, fail = mark_confirmed_batch(ws, selected)
                    load_ledger.clear()
                    st.success(f"✅ {len(ok)}개 처리 완료"
                               + (f" / 실패 {len(fail)}개" if fail else ""))
                    if fail:
                        st.warning(f"실패한 UID (시트에 없음): {', '.join(fail)}")
                    st.session_state.pop("last_results", None)
                    st.rerun()
                except Exception as e:
                    st.error(f"처리 실패: {e}")

# ─── 🟣 하이퍼리퀴드(오하요) 지갑 조회 ───
st.divider()
st.subheader("🟣 하이퍼리퀴드(오하요) 지갑 조회")
st.caption(
    "하이퍼리퀴드 체인의 공개 조회 API로 지갑 정보를 가져옵니다. "
    "오하요 외부 거래(다른 프론트엔드에서 한 거래)도 전부 포함된 **하이퍼리퀴드 전체 거래량**입니다. "
    "**트레이딩룸 심사에는 하이퍼리퀴드 전체 거래량이 아니라 아래의 '오하요 거래량 (최근 30일)' 값을 씁니다.**"
)

hl_wallet_input = st.text_input(
    "지갑 주소 (0x + 16진수 40자리)",
    value="",
    placeholder="0x0000000000000000000000000000000000000000",
    key="hl_wallet_input",
)

if st.button("🔎 지갑 조회", key="hl_lookup_btn"):
    # 이전 결과 먼저 비우기 (주소 형식 오류일 때 묵은 결과 남지 않게)
    st.session_state.pop("hl_last_result", None)
    st.session_state.pop("ohayo_last_result", None)

    wallet_clean = hl_wallet_input.strip()
    if not wallet_clean:
        st.warning("지갑 주소를 입력하세요.")
    elif not _is_valid_evm_address(wallet_clean):
        st.error("0x로 시작하는 42자(0x + 16진수 40자리) 주소를 입력하세요.")
    else:
        with st.spinner("하이퍼리퀴드 + 오하요 조회 중..."):
            hl_res = lookup_hyperliquid(wallet_clean)
            ohayo_res = lookup_ohayo_wallet_volume(wallet_clean)
        hl_res["wallet"] = wallet_clean
        hl_res["queried_at"] = datetime.now(KST).strftime("%Y-%m-%d %H:%M:%S")
        ohayo_res["wallet"] = wallet_clean
        ohayo_res["queried_at"] = hl_res["queried_at"]
        st.session_state["hl_last_result"] = hl_res
        st.session_state["ohayo_last_result"] = ohayo_res

if st.session_state.get("hl_last_result"):
    r = st.session_state["hl_last_result"]

    def _fmt_money(v):
        if v is None:
            return "조회 실패"
        return f"${v:,.2f}"

    def _fmt_last_fill(ts):
        if ts == "error":
            return "조회 실패"
        if ts is None:
            return "-"
        try:
            dt = datetime.fromtimestamp(ts / 1000, tz=timezone.utc).astimezone(KST)
            return dt.strftime("%Y-%m-%d %H:%M:%S")
        except Exception:
            return "조회 실패"

    all_zero_no_fills = (
        r["portfolio_ok"] and r["fills_ok"]
        and r["month_vlm"] == 0
        and r["all_time_vlm"] == 0
        and r["account_value"] == 0
        and r["last_fill_ts"] is None
    )

    st.markdown(f"**조회 지갑:** `{r['wallet']}`  ·  **조회 시각 (KST):** {r['queried_at']}")

    rows = [
        {"항목": "하이퍼리퀴드 전체 거래량 — 최근 한 달 (하이퍼리퀴드 제공값)",
         "값": _fmt_money(r["month_vlm"])},
        {"항목": "하이퍼리퀴드 전체 거래량 — 전체기간",
         "값": _fmt_money(r["all_time_vlm"])},
        {"항목": "계정 가치 (하이퍼리퀴드 제공값)",
         "값": _fmt_money(r["account_value"])},
        {"항목": "마지막 거래 시각 (KST)",
         "값": _fmt_last_fill(r["last_fill_ts"])},
    ]
    st.dataframe(pd.DataFrame(rows), use_container_width=True, hide_index=True)

    if all_zero_no_fills:
        st.info("거래 기록 없음 — 주소를 다시 확인하세요.")

    if not r["portfolio_ok"] or not r["fills_ok"]:
        failed = []
        if not r["portfolio_ok"]:
            failed.append("포트폴리오")
        if not r["fills_ok"]:
            failed.append("체결 내역")
        st.warning(f"일부 조회 실패: {', '.join(failed)}. 잠시 후 다시 시도해보세요.")

# ─── 오하요 거래량 (최근 30일) ───
if st.session_state.get("ohayo_last_result"):
    o = st.session_state["ohayo_last_result"]
    st.markdown("#### 오하요 거래량 (최근 30일)")

    # period.to가 있으면 "기준: <하루 전> 까지" 작게 표시
    if o.get("period_to"):
        pt = o["period_to"]
        base_label = None
        try:
            # ms epoch 숫자
            if isinstance(pt, (int, float)):
                dt = datetime.fromtimestamp(pt / 1000, tz=timezone.utc).astimezone(KST)
            else:
                # ISO 문자열
                s = str(pt).rstrip("Z")
                try:
                    dt = datetime.fromisoformat(s)
                except ValueError:
                    dt = datetime.fromisoformat(s[:19])
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                dt = dt.astimezone(KST)
            base = (dt - timedelta(days=1)).strftime("%Y-%m-%d")
            base_label = f"기준: {base}까지"
        except Exception:
            base_label = f"기준: {pt}"
        if base_label:
            st.caption(base_label)

    status = o.get("status")

    def _fmt_money_o(v):
        if v is None:
            return "조회 실패"
        return f"${v:,.2f}"

    def _fmt_last_trade(v):
        if v is None:
            return "-"
        try:
            if isinstance(v, (int, float)):
                dt = datetime.fromtimestamp(v / 1000, tz=timezone.utc).astimezone(KST)
            else:
                s = str(v).rstrip("Z")
                try:
                    dt = datetime.fromisoformat(s)
                except ValueError:
                    dt = datetime.fromisoformat(s[:19])
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                dt = dt.astimezone(KST)
            return dt.strftime("%Y-%m-%d %H:%M:%S")
        except Exception:
            return "조회 실패"

    if status in ("ok", "ok_partial"):
        vol_display = _fmt_money_o(o["volume30"])
        if status == "ok_partial":
            vol_display = f"{vol_display}  ⚠️ 오하요 계산 중, 바뀔 수 있음"
        rows_o = [
            {"항목": "오하요 거래량 (최근 30일)", "값": vol_display},
            {"항목": "거래 횟수", "값": str(o["trade_count"]) if o["trade_count"] is not None else "-"},
            {"항목": "마지막 거래 (KST)", "값": _fmt_last_trade(o["last_trade_at"])},
        ]
        st.dataframe(pd.DataFrame(rows_o), use_container_width=True, hide_index=True)
        if status == "ok_partial":
            st.caption("⚠️ 서버가 아직 거래량 계산을 끝내지 못했습니다 (volumeStatus=partial). 잠시 뒤 다시 조회하면 확정값이 나옵니다.")
    elif status == "no_volume":
        # 거래 횟수/마지막 거래는 있을 수 있으니 같이 보여줌
        rows_o = [
            {"항목": "오하요 거래량 (최근 30일)", "값": "집계 대기 중 (서버가 금액을 아직 못 보냄)"},
            {"항목": "거래 횟수", "값": str(o["trade_count"]) if o["trade_count"] is not None else "-"},
            {"항목": "마지막 거래 (KST)", "값": _fmt_last_trade(o["last_trade_at"])},
        ]
        st.dataframe(pd.DataFrame(rows_o), use_container_width=True, hide_index=True)
        st.info("거래량 금액만 아직 집계되지 않았습니다 (null 응답). 거래 횟수/마지막 거래는 위 표 참고.")
    elif status == "not_registered":
        st.info("우리 코드(BULDANTA) 가입 아님")
    elif status == "ambiguous":
        st.warning("같은 모양 주소가 여러 명이라 자동 확인 불가 — 관리자 확인")
    elif status == "not_in_list":
        st.info("가입은 확인됐으나 30일 목록에 없음")
    elif status == "calculating":
        st.warning("오하요 계산 중 (서버 503), 1~2분 뒤 다시 조회")
    elif status == "bad_gateway":
        st.error("서버 연결 오류 (502 Bad Gateway) — 잠시 뒤 다시 조회")
    elif status == "timeout":
        st.warning("서버 응답 시간 초과 — 재배포 직후일 수 있음. 잠시 뒤 다시 조회")
    else:
        st.error("조회 실패 (알 수 없는 오류)")

    # 응답이 유난히 오래 걸렸으면 안내 (재배포 직후 등)
    if o.get("elapsed_sec", 0) >= 30 and status not in ("timeout",):
        st.caption(f"⏱️ 이번 조회에 {o['elapsed_sec']:.0f}초 걸렸습니다 (서버 깨우는 중일 수 있음). 다음 조회부턴 빨라집니다.")

st.caption("※ 현재 잔고는 OKX가 추천인에게 제공하지 않아 표시할 수 없어요. 대신 누적 입금액을 보여줍니다.")
