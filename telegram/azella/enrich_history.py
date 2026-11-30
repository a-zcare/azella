"""Optional batch enrichment of staged catalog, never posts or changes SQLite.

Run locally. Network requests only when --online is passed. Existing source text
and local photos are preserved; ambiguous matches remain flagged for review.
"""
from contextlib import nullcontext
import argparse
import asyncio
import json
import os
from collections import Counter
from pathlib import Path
import httpx

from azella_core.providers import exact_name
from azella_core.catalog import safe_enrich

TMDB="https://api.themoviedb.org/3"


async def classify_media(client, item, token):
    if not token:
        return dict(item), False, "TMDB_API_KEY missing"
    year=str(item.get("year",""))
    matches=[]
    for kind in ("movie","tv"):
        try:
            r=await client.get(f"{TMDB}/search/{kind}",
                params={"api_key":token,"query":item["title"],"language":"ru-RU"})
            r.raise_for_status()
            for found in r.json().get("results",[]):
                if (len(year) == 4
                        and str(found.get("release_date" if kind=="movie" else "first_air_date", ""))[:4] == year
                        and exact_name(item['title']) in {
                            exact_name(found.get('title' if kind=='movie' else 'name', '')),
                            exact_name(found.get('original_title' if kind=='movie' else 'original_name', ''))}):
                    matches.append((kind,found))
        except (httpx.HTTPError,ValueError,KeyError,TypeError):
            return dict(item),False,"TMDB request failed"
    if len(matches)!=1:
        return dict(item),False,f"ambiguous media matches: {len(matches)}"
    kind,_=matches[0]
    result=dict(item)
    result["category"]="movie" if kind=="movie" else "series"
    result.pop("classification_pending",None)
    return result,True,"TMDB classified"


async def process(items, *, online=False):
    stats=Counter()
    results=[]
    token=os.getenv("TMDB_API_KEY","").strip()
    async with (httpx.AsyncClient(timeout=12) if online else nullcontext(None)) as client:
        for original in items:
            item=dict(original)
            category=item["category"]
            if category=="movie" and item.get("classification_pending"):
                if online:
                    item,ok,note=await classify_media(client,item,token)
                    if not ok:
                        item["review_reason"]=note
                        stats["media_review"]+=1
                    else: stats["media_classified"]+=1
                else: stats["media_review"]+=1
            if online and item["category"] in ("book","movie","series"):
                result = await safe_enrich(item['category'], item)
                item = result.payload
                if result.confident and not item.get('classification_pending'):
                    stats['enriched'] += 1
                else:
                    item.setdefault('review_reason', result.note)
                    if result.suggestions:
                        item['enrichment_review'] = result.suggestions
                    stats['enrichment_review'] += 1
            if item["category"]=="place" and not item.get("map_url"):
                item.setdefault("review_reason","Missing verified map URL")
                stats["place_review"]+=1
            results.append(item)
    stats["total"]=len(results)
    return results,dict(stats)


def main():
    p=argparse.ArgumentParser(description="Enrich staged catalog; never publish")
    p.add_argument("--input",type=Path,default=Path("data/import_staging/catalog_preview.json"))
    p.add_argument("--output",type=Path,default=Path("data/import_staging/catalog_enriched.json"))
    p.add_argument("--online",action="store_true",help="Use Open Library and TMDB (if configured)")
    args=p.parse_args()
    if args.input.resolve()==args.output.resolve():
        p.error("Output must differ from input")
    entries=json.loads(args.input.read_text(encoding="utf-8"))
    result,stats=asyncio.run(process(entries,online=args.online))
    args.output.parent.mkdir(parents=True,exist_ok=True)
    args.output.write_text(json.dumps(result,ensure_ascii=False,indent=2),encoding="utf-8")
    print(json.dumps(stats,ensure_ascii=False,indent=2))


if __name__=="__main__":
    main()
