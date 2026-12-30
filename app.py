"""Search microservice.

API configuration is in ``config/api-conf.yaml``.

Usage:
    python app.py
    OR
    uvicorn app:app --host 0.0.0.0 --port 8000 --reload
"""

import gzip
import json
import os
from pathlib import Path
from typing import Annotated, Any, Dict

import numpy as np
import uvicorn
import yaml
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Query
from starlette import status
from fastapi.responses import PlainTextResponse, RedirectResponse

from models import RetrievalResponse, RunRetrievalResponse
from elasticsearch import Elasticsearch, helpers
from sentence_transformers import SentenceTransformer

load_dotenv()

CONFIG_PATH = Path(__file__).parent / "config" / "api-conf.yaml"


def load_config(path: Path) -> Dict[str, Any]:
    """Loads the API configuration from a YAML file.

    Args:
        path: YAML file path.

    Raises:
        FileNotFoundError: If the YAML file does not exist.

    Returns:
        A dictionary containing the API configuration.
    """
    if not path.is_file():
        raise FileNotFoundError(f"Configuration file not found: {path}")

    with path.open(encoding="utf-8") as file:
        return yaml.safe_load(file)["api"]


config = load_config(CONFIG_PATH)


app = FastAPI(
    title=config["title"],
    summary=config.get("summary"),
    description=config["description"],
    version=config["version"],
    contact=config.get("contact"),
    openapi_tags=config.get("tags"),
    docs_url=config["docs"]["swagger_ui"],
    redoc_url=config["docs"]["redoc"],
    openapi_url=config["docs"]["openapi_json"],
)

API_KEY = os.environ.get("ELASTICSEARCH_API_KEY")
ES_URL = os.environ.get("ELASTICSEARCH_URL", "http://localhost:9200")
if API_KEY:
    es_client = Elasticsearch(ES_URL, headers={"X-API-Key": API_KEY})
else:
    es_client = Elasticsearch(ES_URL)
    
ES_INDEX_NAME = os.environ.get("INDEX_NAME", "products")
ES_COLLECTION_PATH = os.environ.get("COLLECTION_PATH", "data/collection.trec")
CATALOGUE_PATH = "data/product_catalogue_esci.jsonl"
EMBEDDINGS_PATH = "data/embeddings.npy"
DOCIDS_PATH = "data/docids.txt"

#embedding model (load once)
model = SentenceTransformer("all-MiniLM-L6-v2")

#analyzer + stemming
settings = {
    "analysis": {
        "tokenizer": {
            "my_tokenizer": {
                "type": "pattern",
                "pattern": "[\\W_]+"
            }
        },
        "analyzer": {
            "my_analyzer": {
                "type": "custom",
                "tokenizer": "my_tokenizer",
                "filter": ["lowercase", "stop", "porter_stem"]
            }
        }
    }
}

#fields
mappings = {
    "properties": {
        "title": {"type": "text", "analyzer": "my_analyzer"},
        "description": {"type": "text", "analyzer": "my_analyzer"},
        "bullets": {"type": "text", "analyzer": "my_analyzer"},
        "brand": {"type": "text", "analyzer": "my_analyzer"},
        "color": {"type": "text", "analyzer": "my_analyzer"},
        "embedding": {"type": "dense_vector", "dims": 384, "index": True, "similarity": "cosine"}
    }
}


#one prod. per line for reading
def get_products():
    file = gzip.open(ES_COLLECTION_PATH, "rt", encoding="utf-8")
    for line in file:
        parts = line.rstrip("\n").split("\t")
        if len(parts) < 2:
            continue
        doc_id = parts[0]
        title = parts[1]
        description = ""
        if len(parts) > 2:
            description = parts[2]
        yield {"_index": ES_INDEX_NAME, "_id": doc_id, "title": title, "description": description}
    file.close()


#catalogue infos (trecid = doc_id)
def get_catalogue():
    file = open(CATALOGUE_PATH, encoding="utf-8")
    for line in file:
        product = json.loads(line)
        yield {
            "_op_type": "update",
            "_index": ES_INDEX_NAME,
            "_id": str(product["trecid"]),
            "doc": {
                "bullets": product["product_bullet_point"] or "",
                "brand": product["product_brand"] or "",
                "color": product["product_color_name"] or ""
            }
        }
    file.close()


#embeddings (computed in Google Colab, line x in docids.txt = row x in embeddings.npy)
def get_embeddings():
    vectors = np.load(EMBEDDINGS_PATH, mmap_mode="r")
    file = open(DOCIDS_PATH, encoding="utf-8")
    for row, line in enumerate(file):
        yield {
            "_op_type": "update",
            "_index": ES_INDEX_NAME,
            "_id": line.strip(),
            "doc": {"embedding": vectors[row].tolist()}
        }
    file.close()


#search 1: same words
def lexical_search(query):
    body = {"multi_match": {"query": query, "fields": ["title^3", "brand^2", "bullets", "description", "color"]}}
    result = es_client.search(index=ES_INDEX_NAME, query=body, size=100, source=False)
    return [hit["_id"] for hit in result["hits"]["hits"]]


#search 2: same meaning
def knn_search(query):
    vector = model.encode(query, normalize_embeddings=True).tolist()
    knn = {"field": "embedding", "query_vector": vector, "k": 100, "num_candidates": 500}
    result = es_client.search(index=ES_INDEX_NAME, knn=knn, size=100, source=False)
    return [hit["_id"] for hit in result["hits"]["hits"]]


#merge both lists by rank: score = 1/(60 + rank)
def rrf(list_a, list_b):
    scores = {}
    for results in (list_a, list_b):
        for rank, doc_id in enumerate(results, start=1):
            scores[doc_id] = scores.get(doc_id, 0) + 1 / (60 + rank)
    return sorted(scores.items(), key=lambda x: x[1], reverse=True)


@app.get("/", include_in_schema=False)
def redirect_to_docs() -> RedirectResponse:
    """Redirects the root path to the Swagger UI."""
    return RedirectResponse(
        url=config["docs"]["swagger_ui"], status_code=status.HTTP_302_FOUND
    )


@app.get("/health", **config["endpoints"]["health"])
def test() -> PlainTextResponse:
    """Checks if the service is running."""
    return PlainTextResponse("Service is running!")


@app.get("/index", **config["endpoints"]["index"])
def index() -> PlainTextResponse:
    """Triggers (re)indexing of all documents."""
    if not es_client.ping():
        raise HTTPException(
            status_code=503,
            detail="Elasticsearch is not reachable. Check the URL in the environment variables.",
        )

    if not os.path.exists(ES_COLLECTION_PATH):
        raise HTTPException(
            status_code=404,
            detail="Collection file not found. Check the COLLECTION_PATH environment variable.",
        )

    if not os.path.exists(EMBEDDINGS_PATH) or not os.path.exists(DOCIDS_PATH):
        raise HTTPException(status_code=404, detail="Embeddings not found in data/.")

    #delete index in case it exists
    if es_client.indices.exists(index=ES_INDEX_NAME):
        es_client.indices.delete(index=ES_INDEX_NAME)
    es_client.indices.create(index=ES_INDEX_NAME, settings=settings, mappings=mappings)
    print("index created")

    #corpus
    helpers.bulk(es_client, get_products())
    print("step 1 done")

    #catalogue
    helpers.bulk(es_client, get_catalogue(), raise_on_error=False)
    print("step 2 done")

    #embeddings
    helpers.bulk(es_client.options(request_timeout=300), get_embeddings())
    print("step 3 done")

    return PlainTextResponse("Indexing done!", status_code=status.HTTP_200_OK)


@app.get("/ranking", **config["endpoints"]["ranking"])
def retrieve(
    query: Annotated[
        str,
        Query(min_length=1, description="Search query.", examples=["running shoes"]),
    ],
    b_online: Annotated[
        bool,
        Query(description="If true, return SERP for online search.", examples=[True]),
    ] = True,
) -> RetrievalResponse | RunRetrievalResponse:
    """Retrieves ranked results for a query."""
    if not es_client.ping():
        raise HTTPException(
            status_code=503,
            detail="Elasticsearch is not reachable. Check the URL in the environment variables.",
        )

    if not es_client.indices.exists(index=ES_INDEX_NAME):
        raise HTTPException(status_code=404, detail="Index not found.")

    results = rrf(lexical_search(query), knn_search(query))

    if b_online:
        doc_ids = [doc_id for doc_id, score in results]
        return RetrievalResponse(itemlist=doc_ids, num_found=len(doc_ids))

    #tiny minus per rank, so that no scores are equal
    doc_list = []
    for rank, (doc_id, score) in enumerate(results, start=1):
        doc_list.append((doc_id, rank, score - rank * 0.000001))
    return RunRetrievalResponse(doc_list=doc_list)


if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=8000)
