EXPECTED_ENDPOINTS = {
    ("/health", "get"),
    ("/tickets", "get"),
    ("/tickets", "post"),
    ("/tickets/stats", "get"),
    ("/tickets/{ticket_id}", "get"),
    ("/tickets/{ticket_id}/status", "post"),
    ("/tickets/{ticket_id}/process", "post"),
    ("/tickets/{ticket_id}/events", "get"),
    ("/knowledge", "get"),
    ("/knowledge", "post"),
    ("/knowledge/{document_id}", "get"),
    ("/knowledge/{document_id}", "patch"),
    ("/knowledge/search", "post"),
    ("/knowledge/{document_id}/index", "post"),
    ("/knowledge/chunks/{chunk_id}", "get"),
    ("/evaluation/latest", "get"),
    ("/integrations/tickets", "post"),
    ("/integrations/tickets/{ticket_id}/process", "post"),
}


def test_docs_and_openapi_are_served(client):
    assert client.get("/docs").status_code == 200

    response = client.get("/openapi.json")
    assert response.status_code == 200
    spec = response.json()

    # Exactly these endpoints: nothing extra. No DELETE anywhere, and no search/embed endpoints yet.
    actual = {(path, method) for path, operations in spec["paths"].items() for method in operations}
    assert actual == EXPECTED_ENDPOINTS
    assert {"TicketCreate", "TicketRead", "TicketListResponse", "TicketStats", "StatusUpdate", "AuditEventRead",
        "KnowledgeDocumentCreate", "KnowledgeDocumentRead", "KnowledgeDocumentSummary", "KnowledgeDocumentUpdate",
        "KnowledgeSearchRequest", "KnowledgeSearchResponse", "RetrievedChunkRead", "IndexResultRead",
        "KnowledgeChunkRead", "EvaluationReport", "IntegrationTicketCreate", "IntegrationIntakeResponse",
        "IntegrationProcessResponse"} <= set(
        spec["components"]["schemas"]
    )


def test_cors_allows_only_the_configured_frontend_origin(client):
    from app.core.config import settings

    response = client.options(
        "/tickets",
        headers={"Origin": settings.frontend_origin, "Access-Control-Request-Method": "GET"},
    )

    assert response.status_code == 200
    assert response.headers["access-control-allow-origin"] == settings.frontend_origin


def test_cors_rejects_an_unconfigured_origin(client):
    response = client.options(
        "/tickets",
        headers={"Origin": "https://evil.example.com", "Access-Control-Request-Method": "GET"},
    )

    assert "access-control-allow-origin" not in response.headers
