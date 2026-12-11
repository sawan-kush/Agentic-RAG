"""Temporary diagnostic: is Pinecone slow one at a time, or only when 3 queries run in parallel?
Put this file in the backend folder (next to create_index.py), then run:  python test_pinecone_speed.py
Delete it afterwards. It only reads from Pinecone; it changes nothing."""
import time
from concurrent.futures import ThreadPoolExecutor

from app.config import pinecone_index  # loads your .env and connects to your Pinecone index

vector = [0.01] * 1536  # a dummy vector: only the timing matters


def one_query(_):
    t = time.perf_counter()
    pinecone_index.query(vector=vector, top_k=12, include_metadata=True)
    return round(time.perf_counter() - t, 2)


print("1) one at a time (5 queries):", [one_query(0) for _ in range(5)])

with ThreadPoolExecutor(3) as pool:
    print("2) 3 in parallel:           ", list(pool.map(one_query, range(3))))

with ThreadPoolExecutor(3) as pool:
    print("3) 3 in parallel, again:    ", list(pool.map(one_query, range(3))))