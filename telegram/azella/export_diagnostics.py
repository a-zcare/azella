"""Privacy-preserving diagnostics for Telegram Desktop exports.

Print counts and identifiers only; never upload or print message text.
"""
import argparse
import json
from collections import Counter
from pathlib import Path


def analyze(data):
    messages=data.get("messages",[])
    if not isinstance(messages,list):
        raise ValueError("Expected Telegram Desktop JSON messages array")
    service=[]
    reply=Counter()
    photo=Counter()
    for msg in messages:
        if not isinstance(msg,dict):
            continue
        if msg.get("type")=="service":
            service.append({
                "id":msg.get("id"), "action":msg.get("action"),
                "title":msg.get("title"), "reply_to":msg.get("reply_to_message_id")
            })
        if msg.get("type")=="message":
            reply[str(msg.get("reply_to_message_id","none"))]+=1
            if msg.get("photo"): photo["with_photo"]+=1
    return {
        "messages":len(messages),
        "service_events":service,
        "reply_to_top":reply.most_common(25),
        "photos":photo["with_photo"],
        "note":"Topic IDs may be absent from Telegram Desktop JSON. Reply IDs are not reliably topic IDs."
    }


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument("export",type=Path)
    args=parser.parse_args()
    result=analyze(json.loads(args.export.read_text(encoding="utf-8")))
    print(json.dumps(result,ensure_ascii=False,indent=2))


if __name__=="__main__":
    main()
