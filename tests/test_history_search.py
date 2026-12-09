"""Cross-check working-history evidence with the pinned InsightMem oracle."""

from test_deepseek_compaction_archive import _run


def test_history_returns_long_log_and_code_evidence_with_original_offsets(tmp_path):
    _run(tmp_path, r'''
import hashlib, json, os
from ruocun.memory.history_search import search_history
from ruocun.memory.history_store import HistoryStore
from ruocun.memory.project_store import ProjectMemory
from ruocun.memory.project_vectors import configureVectors
from ruocun.platform.windows.durable_file import ensure_private_dir
from ruocun.session.conversation import Conversation
from ruocun.session.session import Session

async def run():
    project = ProjectMemory(root/'account', root)
    store = HistoryStore(project)
    store.enable()
    workspace_id = hashlib.sha256(os.path.normcase(str(root.resolve())).encode()).hexdigest()[:20]
    base = project.user_root/'sessions'/workspace_id
    ensure_private_dir(base.parent)
    ensure_private_dir(base)
    session = Session('system', 'synthetic', env={})
    conversation = await Conversation.open(base/'original','original',root,runtime,session,'',resume=False)
    ticket = await conversation.queue_user(session, 'Review the pagination regression.')
    await conversation.consume_user(session, ticket.input_id)
    runlog = (
        ('running scenario row key unchanged at checkpoint\n' * 70)
        + 'case regression expected cursor=51, got 50\n'
        + ('running scenario row key unchanged at checkpoint\n' * 70)
    )
    calls = [
        {'role':'assistant','tool_calls':[{'id':'check','type':'function','function':{
            'name':'Bash','arguments':json.dumps({'command':'pytest tests/test_cursor.py'})}}]},
        {'role':'tool','tool_call_id':'check','content':runlog},
        {'role':'assistant','content':'src/code/CursorStore.py calls recoverPageCursor after restart.'},
        {'role':'assistant','content':'Now let me check the implementation.'},
        {'role':'assistant','content':'src/code/CursorStore.py calls recoverPageCursor after restart.'},
    ]
    await conversation.replace_context(session, [*session.messages,*calls])
    await conversation.close()
    store.backfill(runtime)
    log = await search_history(project, 'expected cursor=51, got 50', limit=1)
    assert len(log) == 1 and log[0].role == 'tool' and 'expected cursor=51, got 50' in log[0].text, log
    assert log[0].text == runlog[log[0].start:log[0].end] and log[0].start > 0
    code = await search_history(project, 'recoverPageCursor', limit=2)
    assert code[0].text == calls[2]["content"], code
    assert sum(hit.text == calls[2]["content"] for hit in code) == 1, code
    process_only = await search_history(project, 'implementation', limit=2)
    assert all(hit.text != calls[3]['content'] for hit in process_only), process_only

    vectors = root / "offline.vec"
    configureVectors(project, 'local', model=str(vectors), allow_history=True)
    assert not await search_history(project, '断层', limit=1)
    vectors.write_text("2 2\nrecoverpagecursor 1 0\n断层 1 0\n", encoding='utf-8')
    dense = await search_history(project, '断层', limit=1)
    assert len(dense) == 1 and dense[0].text == calls[2]['content'], dense

asyncio.run(run())
''')


def test_automatic_history_projects_prior_runner_turns_to_verifiable_observations(tmp_path):
    _run(tmp_path, r'''
import hashlib, json, os
from ruocun.memory.history_search import recall_task_history, search_history
from ruocun.memory.history_store import HistoryStore
from ruocun.memory.project_projection import filter_projection, memory_versions
from ruocun.memory.project_store import ProjectMemory
from ruocun.platform.windows.durable_file import ensure_private_dir
from ruocun.session.conversation import Conversation
from ruocun.session.session import Session

def turn(marker, task, observation=None):
    return json.dumps({'prompt': task, 'instructions': 'One action starting with ' + marker,
                       'last_observation': observation}, ensure_ascii=False)

async def run():
    project = ProjectMemory(root/'account', root)
    store = HistoryStore(project)
    store.enable()
    workspace_id = hashlib.sha256(os.path.normcase(str(root.resolve())).encode()).hexdigest()[:20]
    base = project.user_root/'sessions'/workspace_id
    ensure_private_dir(base.parent)
    ensure_private_dir(base)
    common = 'List files and run the checker. Return a JSON action.'
    for sid, issue, evidence in [
        ('past', 'Recover the previous invoice', 'src/billing/cursor.py:19: InvoiceCursor.advance'),
        ('other', 'Resolve repeated flag', common),
        ('current', 'InvoiceCursor.advance', 'InvoiceCursor.advance should not retrieve this active session'),
    ]:
        session = Session('system', 'synthetic', env={})
        convo = await Conversation.open(base/sid, sid, root, runtime, session, '', resume=False)
        marker = sid + '_synthetic_tag'
        for text in [turn(marker, common+'\n'+issue), turn(marker, 'Next?', evidence),
                     'Resend one action for '+marker+' as JSON.']:
            ticket = await convo.queue_user(session, text)
            await convo.consume_user(session, ticket.input_id)
            await convo.replace_context(session, [*session.messages, {'role':'assistant', 'content':
                marker+' {"command":"edit InvoiceCursor.advance","thought":"old proposed change"}'}])
        await convo.close()
        store.capture(runtime, sid)

    query = turn('fresh', common+'\n'+'Find InvoiceCursor.advance')
    evidence = await recall_task_history(project, query, 'current')
    assert 'src/billing/cursor.py:19: InvoiceCursor.advance' in evidence, evidence
    assert 'old proposed change' not in evidence and 'synthetic_tag' not in evidence
    refs = memory_versions([{'role':'system','content':evidence}])
    assert len(refs) == 1 and store.read(refs[0][0], context=0).text == 'src/billing/cursor.py:19: InvoiceCursor.advance'
    assert not await recall_task_history(project, turn('fresh', 'Next?', 'InvoiceCursor.advance again'), 'current')
    assert not await recall_task_history(project, 'Resend one action for fresh as JSON.', 'current')
    unrelated = turn('fresh', common+'\n'+'Render RTF diagrams with parallel edges and curved shapes')
    assert not await recall_task_history(project, unrelated, 'current')
    assert any('past_synthetic_tag' in hit.text for hit in await search_history(project, 'past_synthetic_tag'))
    assert store.forget(refs[0][0])
    assert not store.permits(refs[0][0])
    projected = filter_projection([{'role':'system','content':evidence}], lambda ref, _: store.permits(ref))
    assert 'InvoiceCursor.advance' not in projected[0]['content']

    # Cutting only the last word can leave a prefix starting at zero, with no second
    # span. The prefix still contains its old action marker and must not become a new task.
    session = Session('system', 'synthetic', env={})
    convo = await Conversation.open(base/'partial', 'partial', root, runtime, session, '', resume=False)
    original = json.dumps({'instructions':'Return one action starting with ArchiveCursorMarker',
                           'last_observation':None, 'prompt':'Inspect ArchiveCursorMarker. Redact this last note.'})
    ticket = await convo.queue_user(session, original)
    await convo.consume_user(session, ticket.input_id)
    await convo.close()
    store.capture(runtime, 'partial')
    source = next(row for row in store.rows() if row.session_id == 'partial')
    tail = original.index('Redact')
    prefix = store.reference(source, 0, tail)
    assert store.forget(store.reference(source, tail, len(original)))
    assert store.read(prefix, context=0).text == original[:tail]
    raw_hits = await search_history(project, 'ArchiveCursorMarker')
    assert any(hit.session_id == 'partial' and 'ArchiveCursorMarker' in hit.text for hit in raw_hits)
    assert 'ArchiveCursorMarker' not in await recall_task_history(project, 'Inspect ArchiveCursorMarker', 'current')

asyncio.run(run())
''')
