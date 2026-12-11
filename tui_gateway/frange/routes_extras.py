"""Native compatibility handlers for optional ACP agents & terminal endpoints."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import time
import uuid

from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, StreamingResponse

from .auth import companion_data_dir
from .external_agents.terminal import TerminalHost
from .state import get_registry


def register_extra_routes(app_routes: list, terminal_host: TerminalHost, external_agents, terminal_lifecycle_lock) -> None:
    from starlette.routing import Route

    def local_config():
        path = companion_data_dir() / 'agents.json'
        return json.loads(path.read_text(encoding='utf-8')) if path.is_file() else {}

    def projects():
        config = local_config()
        result = {'Scratch': companion_data_dir() / 'workspace'}
        for project in config.get('projects', []):
            if isinstance(project, dict) and project.get('name') and project.get('path') and Path(project['path']).is_dir():
                result.setdefault(str(project['name']), Path(project['path']))
        return result

    async def list_agents(_req: Request) -> JSONResponse:
        from hermes_platform.resolver import locate_command
        config = local_config()
        definition = next((a for a in config.get('agents', []) if isinstance(a, dict) and a.get('id') == 'freebuff'), {})
        available = bool(locate_command(str(definition.get('command') or 'freebuff')).command) and os.name == 'nt'
        catalog = external_agents.list_agents()
        catalog['agents'] = [agent for agent in catalog['agents'] if agent['id'] != 'freebuff']
        catalog['agents'].append({'id':'freebuff','name':'Freebuff','available':available,'transport':'terminal','source':'builtin','note':None})
        return JSONResponse(catalog)

    async def list_agent_threads(_req: Request) -> JSONResponse:
        return JSONResponse({'threads': external_agents.list_threads()})

    async def create_agent_thread(req: Request) -> JSONResponse:
        try:
            body = await req.json()
            if not isinstance(body, dict) or set(body) - {'agentId', 'project'}:
                raise ValueError('unknown agent')
            if body.get('agentId') != 'freebuff':
                project = body.get('project')
                if project is not None and not isinstance(project, str):
                    raise ValueError('invalid project')
                return JSONResponse(external_agents.create(str(body.get('agentId') or ''), project))
            selected = projects().get(body.get('project') or 'Scratch')
            if selected is None:
                raise ValueError('unknown project')
            tid = str(uuid.uuid4())
            now = int(time.time() * 1000)
            get_registry().put({'threadId':tid,'sessionId':'acp:'+tid,'agent':'freebuff','cwd':str(selected.resolve()),'createdAt':now,'updatedAt':now})
            return JSONResponse({'threadId':tid,'agent':'freebuff','transport':'terminal','project':body.get('project') or 'Scratch'})
        except (ValueError, TypeError) as exc:
            return JSONResponse({'error':str(exc)}, status_code=400)

    def terminal_command(thread_id: str, *, resume: bool = False) -> tuple[list[str], str]:
        from hermes_platform.resolver import locate_command

        record = get_registry().get(thread_id)
        if not record or record.get('agent') != 'freebuff':
            raise ValueError('unknown terminal thread')
        root = companion_data_dir()
        config = local_config()
        cwd = Path(str(record.get('cwd') or '')).resolve()
        if not any(cwd == p.resolve() for p in projects().values()):
            raise ValueError('thread workspace is no longer authorized')
        definition = next((a for a in config.get('agents', []) if isinstance(a, dict) and a.get('id') == 'freebuff'), {})
        command = str(definition.get('command') or 'freebuff')
        args = definition.get('args') or []
        if not isinstance(args, list) or not all(isinstance(a, str) for a in args):
            raise ValueError('invalid local agent configuration')
        resolved = locate_command(command).command
        if not resolved:
            raise ValueError('Freebuff is not installed on this PC')
        cwd.mkdir(parents=True, exist_ok=True)
        argv = [*resolved, *args]
        if resume and '--continue' not in args:
            argv.append('--continue')
        if os.name == 'nt' and argv[0].lower().endswith(('.cmd', '.bat')):
            import subprocess
            argv = [os.environ.get('COMSPEC', 'cmd.exe'), '/d', '/s', '/c', subprocess.list2cmdline(argv)]
        return argv, str(cwd)

    async def terminal_action(req: Request) -> JSONResponse:
        try:
            if req.method == 'GET':
                return JSONResponse(terminal_host.output(req.query_params.get('threadId', ''), int(req.query_params.get('after', '0'))))
            body = await req.json()
            if not isinstance(body, dict) or set(body) - {'threadId', 'data', 'cols', 'rows', 'resume', 'forceRestart'}:
                raise ValueError('invalid terminal request')
            tid = str(body.get('threadId') or '')
            action = req.url.path.rsplit('/', 1)[-1]
            if action in ('start', 'restart'):
                async with terminal_lifecycle_lock:
                    record = get_registry().get(tid) or {}
                    resume = body.get('resume') is not False and (terminal_host.has_session(tid) or record.get('terminalStarted') is True)
                    argv, cwd = terminal_command(tid, resume=resume)
                    if action == 'restart' or body.get('forceRestart') is True:
                        try:
                            await asyncio.to_thread(terminal_host.stop, tid)
                        except ValueError:
                            pass
                    pid = await asyncio.to_thread(terminal_host.start, tid, argv, cwd)
                    record['terminalStarted'] = True
                    get_registry().put(record)
                return JSONResponse({'pid': pid})
            if action == 'input':
                await asyncio.to_thread(terminal_host.input, tid, str(body.get('data') or ''))
            elif action == 'resize':
                await asyncio.to_thread(terminal_host.resize, tid, int(body.get('cols')), int(body.get('rows')))
            elif action == 'stop':
                await asyncio.to_thread(terminal_host.stop, tid)
            else:
                raise ValueError('unknown terminal action')
            return JSONResponse({'ok': True})
        except (ValueError, TypeError, OSError) as exc:
            return JSONResponse({'error': str(exc)}, status_code=400)

    async def terminal_stream(req: Request):
        tid = req.query_params.get('threadId', '')
        try:
            after = int(req.query_params.get('after', '0'))
            terminal_host.output(tid, after)
        except (ValueError, TypeError) as exc:
            return JSONResponse({'error':str(exc)}, status_code=400)
        async def stream():
            cursor = after
            while not await req.is_disconnected():
                state = terminal_host.output(tid, cursor)
                for chunk in state['chunks']:
                    cursor = chunk['seq']
                    yield 'event: chunk\ndata: ' + json.dumps(chunk) + '\n\n'
                if not state['running']:
                    yield 'event: exit\ndata: {}\n\n'
                    break
                await asyncio.sleep(.1)
        return StreamingResponse(stream(), media_type='text/event-stream', headers={'Cache-Control':'no-cache, no-transform','X-Accel-Buffering':'no'})

    async def terminal_page(req: Request):
        name = req.path_params.get('asset') or 'index.html'
        if name not in {'index.html', 'app.js', 'xterm.js', 'fit.js', 'xterm.css'}:
            return JSONResponse({'error':'not found'}, status_code=404)
        return FileResponse(Path(__file__).parent / 'terminal_static' / name, headers={'Cache-Control':'no-store', 'X-Content-Type-Options':'nosniff'})

    app_routes.extend([
        Route("/api/agents", list_agents, methods=["GET"]),
        Route("/api/agents/threads", list_agent_threads, methods=["GET"]),
        Route("/api/agents/threads", create_agent_thread, methods=["POST"]),
        Route("/api/terminal/output", terminal_action, methods=["GET"]),
        Route("/api/terminal/stream", terminal_stream, methods=["GET"]),
        Route("/api/terminal/start", terminal_action, methods=["POST"]),
        Route("/api/terminal/restart", terminal_action, methods=["POST"]),
        Route("/api/terminal/input", terminal_action, methods=["POST"]),
        Route("/api/terminal/resize", terminal_action, methods=["POST"]),
        Route("/api/terminal/stop", terminal_action, methods=["POST"]),
        Route('/terminal', terminal_page, methods=['GET']),
        Route('/terminal/{asset}', terminal_page, methods=['GET']),
    ])
