"""Read-only catalog completeness audit. Never deletes or publishes messages."""
import argparse
import json
import sqlite3
from collections import Counter
from pathlib import Path

REQUIRED={
    "book":("title","author"),
    "movie":("title","year"),
    "series":("title","year"),
    "place":("title","map_url"),
}
OPTIONAL={
    "book":("image_url","genres"),
    "movie":("image_url","director","genres"),
    "series":("image_url","director","genres"),
    "place":("image_url","country","city","best_time","sights","price"),
}


def audit(db_path):
    path=Path(db_path)
    if not path.is_file():
        raise FileNotFoundError(path)
    with sqlite3.connect(f"file:{path.resolve()}?mode=ro",uri=True) as db:
        db.row_factory=sqlite3.Row
        rows=db.execute("SELECT id,category,title,payload FROM items ORDER BY id").fetchall()
    report={"total":len(rows),"categories":dict(Counter(r["category"] for r in rows)),
            "incomplete":[],"needs_enrichment":[],"duplicates":[],"invalid":[]}
    seen={}
    for row in rows:
        try:
            data=json.loads(row["payload"])
            if not isinstance(data,dict):
                raise ValueError("payload is not an object")
        except (ValueError,TypeError) as exc:
            report["invalid"].append({"id":row["id"],"reason":str(exc)})
            continue
        category=row["category"]
        if category not in REQUIRED:
            report["invalid"].append({"id":row["id"],"reason":"unknown category"})
            continue
        missing=[key for key in REQUIRED[category] if not str(data.get(key) or "").strip()]
        if missing:
            report["incomplete"].append({"id":row["id"],"missing":missing})
        optional=[key for key in OPTIONAL[category]
                  if not str(data.get(key) or "").strip()
                  and not (key == 'image_url' and any(data.get(k) for k in ('local_image', 'file_id')))]
        if optional:
            report["needs_enrichment"].append({"id":row["id"],"missing":optional})
        key=(category,str(data.get("title") or row["title"]).strip().casefold(),
             str(data.get("year") or "").strip())
        if key in seen:
            report["duplicates"].append({"id":row["id"],"possible_duplicate_of":seen[key]})
        else:
            seen[key]=row["id"]
    return report


def main():
    parser=argparse.ArgumentParser(description="Read-only Azella full catalog audit")
    parser.add_argument("--database",type=Path,default=Path("data/azella.sqlite3"))
    args=parser.parse_args()
    print(json.dumps(audit(args.database),ensure_ascii=False,indent=2))


if __name__=="__main__":
    main()
