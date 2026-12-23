import sys, datetime, lancedb
from temporal import parse_time_range, strip_time_expression
from models import embed, chat

LANCEDB_PATH = "lancedb"
TABLES = ("chunks", "summaries")

SYSTEM_PROMPT = (
    "You are Recall, an AI assistant that answers questions about what the user saw on their screen. "
    "You are given timestamped OCR text captured from their screen, along with the app name. "
    "Answer from the provided context in at most three plain sentences, without markdown. "
    "If the retrieved content does not appear relevant to the query, say so — do not fabricate an answer."
)


def retrieve(query, top_k=5, start_ts=None, end_ts=None):
    time_range = parse_time_range(query)
    if time_range is None and start_ts is not None and end_ts is not None:
        time_range = (start_ts, end_ts)
    vec = embed([strip_time_expression(query)])[0]

    db = lancedb.connect(LANCEDB_PATH)
    hits = []
    for name in set(TABLES) & set(db.list_tables().tables):
        builder = db.open_table(name).search(vec).limit(top_k * 3)
        if time_range:
            builder = builder.where(f"timestamp >= {time_range[0]} AND timestamp <= {time_range[1]}", prefilter=True)
        hits.extend(builder.to_list())
    hits.sort(key=lambda r: r["_distance"])

    seen = set()
    results = []
    for r in hits:
        key = ("summary", r["timestamp"]) if r.get("is_summary") else r["frame_id"]
        if key in seen:
            continue
        seen.add(key)
        results.append({k: v for k, v in r.items() if k != "vector"})
        if len(results) == top_k:
            break
    return results, time_range


def answer_messages(query, results, time_range):
    ctx = ""
    for r in results:
        ts = datetime.datetime.fromtimestamp(r["timestamp"]).strftime("%a %b %d at %I:%M%p")
        ctx += f"[{ts} | {r['app_name']}]\n{r['chunk_text']}\n\n"

    time_hint = ""
    if time_range:
        start = datetime.datetime.fromtimestamp(time_range[0]).strftime("%A %B %d")
        end = datetime.datetime.fromtimestamp(time_range[1]).strftime("%A %B %d")
        period = start if start == end else f"{start} to {end}"
        time_hint = f"The user is asking about content from {period}. Only reference results from this period.\n\n"

    prompt = (
        f"Query: {query}\n\n{time_hint}Retrieved screen content:\n{ctx}\n"
        "Answer the query based on the retrieved content above. "
        "Reference specific timestamps and app names when possible."
    )
    return [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": prompt},
    ]


def search(query, top_k=5, start_ts=None, end_ts=None):
    results, time_range = retrieve(query, top_k, start_ts, end_ts)
    answer = chat(answer_messages(query, results, time_range)) if results else "No relevant results found."
    return {"answer": answer, "results": results}


if __name__ == "__main__":
    query = " ".join(sys.argv[1:]) or "what was on my screen"
    print(f'Query: "{query}"\n')
    result = search(query)
    print(f"Answer:\n{result['answer']}\n")
    print("Sources:")
    for r in result["results"]:
        print(f"  frame_id={r['frame_id']} | app={r['app_name']} | dist={r['_distance']:.3f}")
