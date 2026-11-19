from tools.agent_operations.progress import evaluate_contract, status_dimensions


def test_reading_is_not_extraction_or_media_verification():
    d = status_dimensions(False, True, 'media', True)
    assert d['extraction'] == 'partial_or_pending'
    assert d['attachments'] == 'on_demand_unverified'


def test_missing_scope_and_pending_reflection_prevent_close():
    c = {'criterion': 'user_text_reading', 'normalized_paths': ['old']}
    assert not evaluate_contract([], c, False)['ready_to_close']
    rows = [{'normalized': 'old', 'user_text_read_complete': True, 'context_complete': False}]
    assert not evaluate_contract(rows, c, True)['ready_to_close']
    assert not evaluate_contract(rows, c, False, True)['ready_to_close']
    assert evaluate_contract(rows, c, False)['ready_to_close']
    c['criterion'] = 'context_complete'
    assert not evaluate_contract(rows, c, False)['ready_to_close']


def test_complete_receipt_is_not_attachment_inventory():
    assert status_dimensions(True, True, None)['attachments'] == 'inventory_not_verified'
