"""LangGraph Studio entry point. DEVELOPMENT ONLY: referenced by studio/langgraph.json, never imported by the app,
and excluded from the Docker image (see .dockerignore).

Run it from INSIDE this folder (its relative paths resolve from the current directory):
    cd backend/studio && langgraph dev
"""
from app.graph import build_graph

graph = build_graph()  # compiled without a checkpointer: `langgraph dev` supplies its own in-memory persistence