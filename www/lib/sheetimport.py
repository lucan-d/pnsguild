"""スプレッドシートCSVからのイベント参加者取り込み。

ネットワーク取得・CSV解析・既存キャラクターとの照合ロジック。
HTMLレンダリングは呼び出し側（lib/admin.py）が行う。
"""
import csv
import difflib
import io
import re
import urllib.request

REQUIRED_COLUMNS = ("Alliance", "User Name", "Unit Type", "Tier",
                    "Troop Size", "Rally Size", "Shift")

_URL_RE = re.compile(r"/spreadsheets/d/([a-zA-Z0-9_-]{10,80})")
_GID_RE = re.compile(r"[#&?]gid=(\d{1,15})")

FETCH_TIMEOUT = 10
MAX_RESPONSE_BYTES = 2 * 1024 * 1024


class SheetImportError(Exception):
    """取り込み処理のユーザー起因エラー（画面にそのまま表示する）。"""


def parse_sheet_url(url):
    """共有URLから (doc_id, gid) を取り出す。解析できなければ None。

    取得先URLはここで検証した doc_id/gid から export_url() で
    組み立てる。ユーザー入力のURLをそのまま fetch することはしない
    （SSRF対策）。
    """
    m = _URL_RE.search(url or "")
    if not m:
        return None
    doc_id = m.group(1)
    gm = _GID_RE.search(url)
    gid = gm.group(1) if gm else "0"
    return doc_id, gid


def export_url(doc_id, gid):
    return "https://docs.google.com/spreadsheets/d/%s/export?format=csv&gid=%s" % (
        doc_id, gid)


def fetch_csv(doc_id, gid):
    """export_url(doc_id, gid) のみを取得する（https固定）。"""
    req = urllib.request.Request(
        export_url(doc_id, gid), headers={"User-Agent": "pnsguild-import/1"})
    try:
        with urllib.request.urlopen(req, timeout=FETCH_TIMEOUT) as resp:
            data = resp.read(MAX_RESPONSE_BYTES + 1)
    except urllib.request.HTTPError as e:
        raise SheetImportError(
            "シートの取得に失敗しました（HTTP %s）。共有設定が"
            "「リンクを知っている全員が閲覧可」になっているか確認してください。"
            % e.code)
    except urllib.request.URLError as e:
        raise SheetImportError("シートの取得に失敗しました（%s）。" % e.reason)
    if len(data) > MAX_RESPONSE_BYTES:
        raise SheetImportError("シートのデータが大きすぎます。")
    return data.decode("utf-8-sig", errors="replace")


def parse_rows(csv_text):
    """CSV本文から参加者行のリストを返す（User Name が空の行は除外）。"""
    reader = csv.DictReader(io.StringIO(csv_text))
    missing = [c for c in REQUIRED_COLUMNS if c not in (reader.fieldnames or [])]
    if missing:
        raise SheetImportError(
            "シートに必要な列がありません: %s" % ", ".join(missing))
    rows = [r for r in reader if (r.get("User Name") or "").strip()]
    if not rows:
        raise SheetImportError("取り込める行がありません（User Name が全て空欄）。")
    return rows


def num(s):
    s = (s or "").replace(",", "").replace(" ", "").replace("　", "").strip()
    return int(s) if s.isdigit() else None


def shift_values(rows):
    """Shift列に実際に出現する値（空白除去・重複排除、出現順）。"""
    seen = []
    for r in rows:
        v = (r.get("Shift") or "").strip()
        if v not in seen:
            seen.append(v)
    return seen


def classify(rows, existing_chars):
    """各行に照合結果を付けて返す。

    各要素: {"row": row, "status": "exact"|"ambiguous"|"new",
             "candidates": [char, ...]}
    - exact: 名前・ギルド完全一致の既存キャラが1件だけ見つかった
    - ambiguous: 名前完全一致だが複数件／ギルドが違う／近似名一致
      （candidates に候補を入れる。管理者の選択が必要）
    - new: 候補なし（新規登録）
    """
    by_name = {}
    for c in existing_chars:
        by_name.setdefault(c["name"], []).append(c)
    names = list(by_name)

    out = []
    for row in rows:
        name = row["User Name"].strip()
        guild = (row.get("Alliance") or "").strip()
        cands = by_name.get(name)
        if cands:
            if len(cands) == 1 and (cands[0].get("guild") or "") == guild:
                out.append({"row": row, "status": "exact", "candidates": cands})
            else:
                out.append({"row": row, "status": "ambiguous", "candidates": cands})
            continue
        close = difflib.get_close_matches(name, names, n=3, cutoff=0.6)
        if close:
            out.append({"row": row, "status": "ambiguous",
                        "candidates": [by_name[n][0] for n in close]})
        else:
            out.append({"row": row, "status": "new", "candidates": []})
    return out
