"""Automatic Bot-DM side-lane transfers into the canonical chat's running turn."""
import asyncio
from types import SimpleNamespace

import pytest
import pytest_asyncio

from tests.fixtures.storage_seed import seed_session
from tests.waiting import async_wait_until

CHAT = 'bot-chat'


class SteerAgent:
    def __init__(self):
        self.steers = []

    def steer(self, text):
        self.steers.append(text)
        return True

    def clear_interrupt(self, *args, **kwargs):
        pass


@pytest_asyncio.fixture
async def bot_chat(tmp_path, monkeypatch):
    from gateway import run
    from gateway.config import GatewayConfig
    from gateway.session import SessionStore
    from gateway.session_authority import initialize_session_authority

    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    monkeypatch.setattr(run, '_load_gateway_config', lambda: {'platform_toolsets': {'cli': []}})
    monkeypatch.setattr('gateway.session_authorities.served_profile_name', lambda home: 'default')
    store = SessionStore(tmp_path / 'sessions', GatewayConfig())
    db = store.persistence
    seed_session(db, CHAT, 'desktop', model='test', cwd=str(tmp_path), title='Bot Chat')
    runner = SimpleNamespace(session_store=store, _session_db=db, adapters={}, _draining=False,
                             _evict_cached_agent=lambda route: None)
    runner._adapter_for_source = lambda source: runner.adapters.get(source.platform)
    authority = await initialize_session_authority(runner, profile_id='default', instance_id='fixture')
    from gateway.session_contract import SessionActor
    actor = SessionActor('uid:1000', 'default', frozenset({'session:read', 'session:submit', 'session:create'}), 'test')
    authority._native_legacy_transports = {actor.transport_id: actor}
    conn = SimpleNamespace(authority=authority, actor=actor)
    agent = SteerAgent()
    first_started, release_first, executed = asyncio.Event(), asyncio.Event(), []
    interrupt_first = []

    async def execute(authority, ref, row):
        executed.append(row['payload']['text'])
        authority.adopt_agent(ref.session_id, row['generation'], agent)
        first_started.set()
        await asyncio.wait_for(release_first.wait(), 30)
        if interrupt_first:
            authority.pending_results[row['admission_id']] = {
                'result': {'final_response': '', 'messages': [], 'interrupted': True}, 'usage': {}}
            return ''
        return 'combined answer'

    monkeypatch.setattr('gateway.session_finite.execute_finite_admission', execute)

    async def deliver(key, text):
        from gateway.session_bot import deliver
        return await deliver(conn, {
            'id': key.rjust(64, '0'), 'profile': 'default', 'message': text})

    yield SimpleNamespace(authority=authority, db=db, deliver=deliver, agent=agent,
                          first_started=first_started, release_first=release_first,
                          executed=executed, home=tmp_path, interrupt_first=interrupt_first)
    release_first.set()
    live = authority.sessions.get(CHAT)
    if live is not None and live.task is not None and not live.task.done():
        await asyncio.wait_for(asyncio.shield(live.task), 30)
    store.close_all_db_handles()


def _rows(rig):
    return {row.request_id: row for row in rig.db.admissions.list(session_id=CHAT, pending_only=False)}


@pytest.mark.asyncio
async def test_a_bot_dm_at_the_fifo_head_steers_into_the_running_turn_and_follows_its_reply(bot_chat):
    first = await bot_chat.deliver('a', 'long-running first DM')
    await asyncio.wait_for(bot_chat.first_started.wait(), 30)

    second = await bot_chat.deliver('b', 'urgent teammate question')

    rows = _rows(bot_chat)
    first_row = rows['bot:' + 'a'.rjust(64, '0')]
    second_row = rows['bot:' + 'b'.rjust(64, '0')]
    assert first_row.status == 'started'
    assert (second_row.status, second_row.outcome, second_row.generation) == (
        'terminal', 'steering', first_row.generation)
    assert bot_chat.agent.steers == ['urgent teammate question']
    assert second['status'] == 'claimed', second

    bot_chat.release_first.set()
    await asyncio.wait_for(bot_chat.authority.sessions[CHAT].task, 30)
    await async_wait_until(
        lambda: 'b'.rjust(64, '0') not in getattr(bot_chat.authority, '_bot_reply_watchers', {}),
        what='bot delivery receipt watcher finished')

    from bots.live_delivery import read_delivery_result
    receipt = read_delivery_result(bot_chat.home, 'b'.rjust(64, '0'))
    assert receipt['status'] == 'settled' and receipt['reply'] == 'combined answer', receipt
    assert bot_chat.executed == ['long-running first DM']
    assert _rows(bot_chat)['bot:' + 'b'.rjust(64, '0')].outcome == 'steered'


@pytest.mark.asyncio
async def test_a_steered_dm_whose_receiving_turn_is_interrupted_settles_cancelled_not_ambiguous(bot_chat):
    """The transfer row carries no result of its own; an interrupted receiving turn is still a
    definite terminal cancellation for the sender, never an ambiguity it might resend into."""
    await bot_chat.deliver('a', 'long-running first DM')
    await asyncio.wait_for(bot_chat.first_started.wait(), 30)
    await bot_chat.deliver('b', 'urgent teammate question')
    assert bot_chat.agent.steers == ['urgent teammate question']

    bot_chat.interrupt_first.append(True)
    bot_chat.release_first.set()
    await asyncio.wait_for(bot_chat.authority.sessions[CHAT].task, 30)
    await async_wait_until(
        lambda: 'b'.rjust(64, '0') not in getattr(bot_chat.authority, '_bot_reply_watchers', {}),
        what='bot delivery receipt watcher finished')

    from bots.live_delivery import read_delivery_result
    receipt = read_delivery_result(bot_chat.home, 'b'.rjust(64, '0'))
    assert receipt['status'] == 'cancelled', receipt
    rows = _rows(bot_chat)
    assert rows['bot:' + 'a'.rjust(64, '0')].outcome == 'interrupted'
    assert rows['bot:' + 'b'.rjust(64, '0')].outcome == 'interrupted'


@pytest.mark.asyncio
async def test_automatic_side_lane_is_bounded_per_running_generation(bot_chat):
    await bot_chat.deliver('a', 'long-running first DM')
    await asyncio.wait_for(bot_chat.first_started.wait(), 30)

    for key, text in (('b', 'second'), ('c', 'third'), ('d', 'fourth')):
        await bot_chat.deliver(key, text)

    rows = _rows(bot_chat)
    outcomes = {rows['bot:' + key.rjust(64, '0')].outcome for key in 'bcd'}
    assert [rows['bot:' + key.rjust(64, '0')].outcome for key in 'bc'] == ['steering', 'steering']
    assert rows['bot:' + 'd'.rjust(64, '0')].status == 'queued'
    assert 'steering' not in outcomes - {'steering', None}  # documents the raw outcomes read above
    assert bot_chat.agent.steers == ['second', 'third']


@pytest.mark.asyncio
async def test_a_dm_never_leapfrogs_an_already_queued_prompt(bot_chat, monkeypatch):
    from gateway.session_contract import SessionActor, SessionRef, Submission

    await bot_chat.deliver('a', 'long-running first DM')
    await asyncio.wait_for(bot_chat.first_started.wait(), 30)
    actor = SessionActor('uid:1000', 'default', frozenset({'session:submit'}), 'test')
    await bot_chat.authority.submit(actor, Submission('human-next', SessionRef('default', CHAT),
                                                      {'text': 'the user already waited'}, 'queue'))

    await bot_chat.deliver('b', 'teammate question')

    rows = _rows(bot_chat)
    assert rows['human-next'].status == 'queued'
    assert rows['bot:' + 'b'.rjust(64, '0')].status == 'queued'
    assert bot_chat.agent.steers == []


@pytest_asyncio.fixture
async def retry_chat(tmp_path, monkeypatch):
    """A Bot Chat whose turns are scripted per text: 'fail-me' blocks then fails transiently,
    'x-turn' blocks as a running turn with a steer-capable agent, everything else answers."""
    from gateway import run
    from gateway.config import GatewayConfig
    from gateway.session import SessionStore
    from gateway.session_authority import initialize_session_authority
    from gateway.session_contract import SessionActor
    from gateway.session_local import create_local_session
    from gateway.session_local_title import title_new_session

    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    monkeypatch.setattr(run, '_load_gateway_config', lambda: {'platform_toolsets': {'cli': []}})
    store = SessionStore(tmp_path / 'sessions', GatewayConfig())
    runner = SimpleNamespace(session_store=store, _session_db=store.persistence, adapters={}, _draining=False,
                             _evict_cached_agent=lambda route: None)
    runner._adapter_for_source = lambda source: runner.adapters.get(source.platform)
    authority = await initialize_session_authority(runner, profile_id='default', instance_id='fixture')
    owner = SessionActor('uid:1000', 'default', frozenset({'session:create', 'session:read', 'session:submit'}), 'native')
    chat = create_local_session(authority, owner, {'request_id': 'bot', 'source': 'gui', 'cwd': str(tmp_path),
                                                    'model': 'fixture', 'toolsets': []})
    title_new_session(authority, chat, 'Bot Chat')
    agent = SteerAgent()
    gates = {'fail-me': asyncio.Event(), 'x-turn': asyncio.Event()}
    started = {'fail-me': asyncio.Event(), 'x-turn': asyncio.Event()}
    executed = []

    async def execute(authority, ref, row):
        text = row['payload']['text']
        executed.append(text)
        if text in gates:
            authority.adopt_agent(ref.session_id, row['generation'], agent)
            started[text].set()
            await asyncio.wait_for(gates[text].wait(), 30)
        if text == 'fail-me':
            authority.pending_results[row['admission_id']] = {
                'result': {'final_response': '', 'messages': [], 'failed': True,
                           'error': 'Error code: 429 - rate limit exceeded'}, 'usage': {}}
            return ''
        return 'x answer' if text == 'x-turn' else 'pong'

    monkeypatch.setattr('gateway.session_finite.execute_finite_admission', execute)

    async def deliver(key, text):
        from gateway.session_bot import deliver
        return await deliver(SimpleNamespace(authority=authority, actor=owner), {
            'id': key.rjust(64, '0'), 'profile': 'default', 'message': text})

    try:
        yield SimpleNamespace(authority=authority, db=store.persistence, chat=chat.session_id, deliver=deliver,
                              agent=agent, gates=gates, started=started, executed=executed, home=tmp_path,
                              runner=runner)
    finally:
        for gate in gates.values():
            gate.set()
        store.close_all_db_handles()


def _retry_rows(rig):
    return {row.request_id: row for row in rig.db.admissions.list(session_id=rig.chat, pending_only=False)}


async def _quiet(rig):
    def quiet():
        authority = rig.authority
        return (not any(not task.done() for task in getattr(authority, '_bot_receipt_tasks', ()))
                and all(live.task is None or live.task.done() for live in authority.sessions.values()))
    await async_wait_until(quiet, timeout=10, what='receipt tasks and drains to go idle')


@pytest.mark.asyncio
async def test_the_derived_retry_steers_into_the_turn_running_when_recovery_admits_it(retry_chat):
    """A transiently failed DM's one retry is the same logical message: admitted (here by startup
    recovery) while another turn runs, it takes the side lane instead of waiting behind it."""
    from gateway.session_bot import recover_bot_deliveries

    await retry_chat.deliver('a', 'fail-me')
    await asyncio.wait_for(retry_chat.started['fail-me'].wait(), 30)
    retry_chat.runner._draining = True  # the original settles while the owner drains: no retry yet
    retry_chat.gates['fail-me'].set()
    await _quiet(retry_chat)
    rows = _retry_rows(retry_chat)
    assert list(rows) == ['bot:' + 'a'.rjust(64, '0')]
    assert rows['bot:' + 'a'.rjust(64, '0')].outcome == 'failed'

    retry_chat.runner._draining = False
    await retry_chat.deliver('e', 'x-turn')
    await asyncio.wait_for(retry_chat.started['x-turn'].wait(), 30)

    # Recovery admits the retry while 'x-turn' is the running claim: it must steer, not queue.
    await recover_bot_deliveries(retry_chat.authority)

    rows = _retry_rows(retry_chat)
    retry_row = rows['bot:' + 'a'.rjust(64, '0') + ':retry']
    x_row = rows['bot:' + 'e'.rjust(64, '0')]
    assert (retry_row.status, retry_row.outcome, retry_row.generation) == (
        'terminal', 'steering', x_row.generation)
    assert retry_chat.agent.steers == ['fail-me']

    retry_chat.gates['x-turn'].set()
    await _quiet(retry_chat)

    from bots.live_delivery import read_delivery_result
    receipt = read_delivery_result(retry_chat.home, 'a'.rjust(64, '0'))
    # The retry rode x-turn's claim: the receipt answers with THAT turn's reply, never the
    # transient failure of the original admission sharing the session.
    assert receipt['status'] == 'settled' and receipt['reply'] == 'x answer', receipt
    assert retry_row.outcome in ('steering',)  # the pre-settle snapshot; re-read below
    settled = _retry_rows(retry_chat)['bot:' + 'a'.rjust(64, '0') + ':retry']
    assert settled.outcome == 'steered'
    assert retry_chat.executed.count('fail-me') == 1, 'the retry never ran as its own turn'
