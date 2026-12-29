from app.services.flow_engine_service import validate_flow_structure


def _base_nodes():
    return [
        {"id": "start", "type": "message", "data": {"isStart": True, "text": "Olá"}},
        {"id": "next", "type": "message", "data": {"text": "Fim", "isFinal": True}},
    ]


def test_validate_flow_structure_accepts_valid_graph():
    nodes = _base_nodes()
    edges = [{"id": "e1", "source": "start", "target": "next"}]
    valid, error = validate_flow_structure(nodes, edges)
    assert valid is True
    assert error is None


def test_validate_flow_structure_rejects_duplicate_node_ids():
    nodes = [
        {"id": "start", "type": "message", "data": {"isStart": True, "text": "Olá"}},
        {"id": "start", "type": "message", "data": {"text": "Fim", "isFinal": True}},
    ]
    valid, error = validate_flow_structure(nodes, [])
    assert valid is False
    assert "duplicado" in (error or "")


def test_validate_flow_structure_rejects_edges_to_unknown_nodes():
    nodes = _base_nodes()
    edges = [{"id": "e1", "source": "start", "target": "missing"}]
    valid, error = validate_flow_structure(nodes, edges)
    assert valid is False
    assert "inexistente" in (error or "")


def test_validate_flow_structure_rejects_edge_without_source_or_target():
    nodes = _base_nodes()
    edges = [{"id": "e1", "source": "start"}]
    valid, error = validate_flow_structure(nodes, edges)
    assert valid is False
    assert "falta source ou target" in (error or "")


def test_validate_flow_structure_accepts_condition_without_text():
    nodes = [
        {"id": "start", "type": "message", "data": {"isStart": True, "text": "Olá"}},
        {"id": "cond", "type": "condition", "data": {"condition": "cliente vip", "text": None}},
        {"id": "end", "type": "message", "data": {"text": "Fim", "isFinal": True}},
    ]
    edges = [
        {"id": "e1", "source": "start", "target": "cond"},
        {"id": "e2", "source": "cond", "target": "end"},
    ]

    valid, error = validate_flow_structure(nodes, edges)

    assert valid is True
    assert error is None


def test_validate_flow_structure_rejects_condition_without_condition():
    nodes = [
        {"id": "start", "type": "message", "data": {"isStart": True, "text": "Olá"}},
        {"id": "cond", "type": "condition", "data": {"text": None}},
        {"id": "end", "type": "message", "data": {"text": "Fim", "isFinal": True}},
    ]
    edges = [
        {"id": "e1", "source": "start", "target": "cond"},
        {"id": "e2", "source": "cond", "target": "end"},
    ]

    valid, error = validate_flow_structure(nodes, edges)

    assert valid is False
    assert "Condição sem conteúdo" in (error or "")


def test_empty_message_still_fails_validation():
    nodes = _base_nodes()
    nodes[0]["data"]["text"] = "  "
    assert validate_flow_structure(nodes, []) == (False, "Mensagem sem texto")
