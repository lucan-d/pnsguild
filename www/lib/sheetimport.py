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

# 実際の列見出しは、Googleフォーム側の仕様変更で多言語の注釈が付くことが
# あるため（例: "ギルド名 ( Alliance TEG / ... )"）、完全一致ではなく
# キーワード部分一致（大文字小文字区別なし）で列を特定する。
_COLUMN_KEYWORDS = {
    "Alliance": (r"alliance",),
    "User Name": (r"user\s*name", r"game\s*name", r"character\s*name"),
    "Unit Type": (r"unit\s*type", r"troop\s*type"),
    "Tier": (r"tier",),
    "Troop Size": (r"troop\s*size", r"march\s*size"),
    "Rally Size": (r"rally\s*size",),
    "Shift": (r"shift", r"available\s*time"),
}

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


def resolve_columns(fieldnames):
    """実際の列名一覧から、論理名（REQUIRED_COLUMNS）→実列名 の対応を作る。

    戻り値: (mapping, missing)。mapping は見つかった分のみ。missing は
    対応する列が1つも見つからなかった論理名のリスト。
    """
    fieldnames = fieldnames or []
    mapping = {}
    used = set()
    for logical in REQUIRED_COLUMNS:
        for name in fieldnames:
            if name in used:
                continue
            if any(re.search(pat, name, re.IGNORECASE)
                   for pat in _COLUMN_KEYWORDS[logical]):
                mapping[logical] = name
                used.add(name)
                break
    missing = [c for c in REQUIRED_COLUMNS if c not in mapping]
    return mapping, missing


def parse_rows(csv_text):
    """CSV本文から参加者行のリストを返す（User Name が空の行は除外）。

    各行は論理名（Alliance, User Name, ...）をキーとする辞書に正規化する。
    実際の列見出しがキーワード一致で特定できない場合はエラーにする。
    """
    reader = csv.DictReader(io.StringIO(csv_text))
    mapping, missing = resolve_columns(reader.fieldnames)
    if missing:
        raise SheetImportError(
            "シートに必要な列が見つかりません: %s" % ", ".join(missing))
    raw_rows = [r for r in reader if (r.get(mapping["User Name"]) or "").strip()]
    if not raw_rows:
        raise SheetImportError("取り込める行がありません（User Name が全て空欄）。")
    return [{logical: (r.get(actual) or "") for logical, actual in mapping.items()}
            for r in raw_rows]


def num(s):
    s = (s or "").replace(",", "").replace(" ", "").replace("　", "").strip()
    return int(s) if s.isdigit() else None


_LEADING_LABEL_RE = re.compile(r"^[A-Za-z][A-Za-z ]*")


def shift_label(raw):
    """Shift列の生値から比較・表示用のラベル（先頭の英単語部分）を抽出する。

    例: "First half ( UTC10:00~14:00 / JST19:00~23:00 / ... )" → "First half"
    "Fulltime 全日可能 Все время" → "Fulltime"
    先頭が英字でなければ（想定外の形式）生値をそのまま使う。
    """
    raw = (raw or "").strip()
    m = _LEADING_LABEL_RE.match(raw)
    label = m.group(0).strip() if m else ""
    return label or raw


def shift_values(rows):
    """Shift列に出現するラベルと、各ラベルに対応する生値一覧を返す。

    シート側の選択肢テキストにUTC/JST等の多言語説明が付いていても、
    先頭の英単語部分（shift_label）でグループ化する。
    戻り値: [(label, [raw1, raw2, ...]), ...]（ラベルの初出順）
    """
    order = []
    by_label = {}
    for r in rows:
        raw = (r.get("Shift") or "").strip()
        label = shift_label(raw)
        raws = by_label.setdefault(label, [])
        if label not in order:
            order.append(label)
        if raw not in raws:
            raws.append(raw)
    return [(label, by_label[label]) for label in order]


def extract_enum(raw, candidates):
    """raw の中から candidates のいずれかを大文字小文字区別なしの単語一致で
    探して返す（candidates 側の表記で返す）。見つからなければ None。

    シート側の選択肢テキストに多言語の注釈が付いていても
    （例: "シューター( shooter / Стрелок )"）、英語表記が含まれていれば拾う。
    """
    text = raw or ""
    for c in candidates:
        if re.search(r"(?i)\b%s\b" % re.escape(c), text):
            return c
    return None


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
