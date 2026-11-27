#!/usr/bin/env python3
"""Teste ponta a ponta do navegador, com contas de demonstração descartáveis.

Requer Playwright e Chromium. Pode testar um servidor já ativo ou iniciá-lo:
  python scripts/browser_test.py --start-local --output-dir results/browser

--runtime-file habilita o teste destrutivo de uma réplica Chat do ambiente de
teste informado. O processo encerrado não é reiniciado por este script.
"""
from __future__ import annotations

import argparse
import asyncio
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import uuid

import httpx
from playwright.async_api import async_playwright, expect

ROOT = Path(__file__).resolve().parents[1]


async def run_browser_test(base_url: str, output: Path, runtime_file: Path | None = None):
    output.mkdir(parents=True, exist_ok=True)
    result = {"started_at": datetime.now(timezone.utc).isoformat(), "base_url": base_url,
              "checks": [], "screenshots": [], "console_errors": []}
    suffix = uuid.uuid4().hex[:8]
    names = ["Gabriel Araujo", "Luisa Reis", "Maria Vitória"]
    usernames = [f"ui_gabriel_{suffix}", f"ui_luisa_{suffix}", f"ui_maria_{suffix}"]
    password = "DemoNexo2026!"
    contexts = []
    pages = []
    unexpected_errors = []
    ws_urls = []
    instrument = """(() => {
      const NativeWebSocket = window.WebSocket;
      window.__nexoTestSockets = [];
      window.__nexoTestBlockWs = false;
      window.WebSocket = class extends NativeWebSocket {
        constructor(url, protocols) {
          super(window.__nexoTestBlockWs ? String(url).replace(/\\/ws$/, '/ws-offline-for-test') : url, protocols);
          window.__nexoTestSockets.push(this);
        }
      };
    })();"""

    def check(name, **details):
        result["checks"].append({"name": name, "passed": True, **details})
        print(f"OK {name}", flush=True)

    async def capture(page, name, full_page=False):
        path = output / name
        await page.screenshot(path=str(path), full_page=full_page)
        result["screenshots"].append(str(path))

    async def register(page, index):
        await page.goto(base_url, wait_until="networkidle")
        await page.locator("#register-tab").click()
        await page.locator("#display-name").fill(names[index])
        await page.locator("#username").fill(usernames[index])
        await page.locator("#password").fill(password)
        await page.locator("#auth-submit").click()
        await expect(page.locator("#chat-screen")).to_be_visible(timeout=25000)
        await expect(page.locator("#empty-status")).to_have_text("Tudo pronto para conversar", timeout=20000)

    async def send(page, text):
        await page.locator("#composer-input").fill(text)
        await page.locator("#send-button").click()
        await expect(page.locator("article[data-message-id] .message-bubble").filter(has_text=text)).to_have_count(1, timeout=15000)

    try:
        async with async_playwright() as playwright:
            executable = os.getenv("CHROMIUM_PATH") or shutil.which("chromium")
            browser = await playwright.chromium.launch(executable_path=executable, headless=True,
                args=["--no-sandbox", "--disable-dev-shm-usage"])
            result["browser"] = browser.version
            for _ in range(3):
                context = await browser.new_context(viewport={"width": 1440, "height": 950}, locale="pt-BR", timezone_id="America/Sao_Paulo")
                await context.add_init_script(instrument)
                page = await context.new_page()
                page.on("pageerror", lambda error: unexpected_errors.append(str(error)))
                page.on("console", lambda message: unexpected_errors.append(message.text) if message.type == "error" and "ws-offline-for-test" not in message.text else None)
                page.on("websocket", lambda socket: ws_urls.append(socket.url))
                contexts.append(context)
                pages.append(page)
            await pages[0].goto(base_url, wait_until="networkidle")
            await capture(pages[0], "01_login_desktop.png")
            await register(pages[0], 0)
            await register(pages[1], 1)
            await register(pages[2], 2)
            check("cadastro de três contas pela interface")

            await pages[0].locator("#new-conversation").click()
            await pages[0].locator("#user-search").fill(usernames[1])
            await pages[0].get_by_label(f"Selecionar {names[1]}", exact=True).check()
            await pages[0].locator("#create-conversation").click()
            await expect(pages[0].locator("#conversation-name")).to_have_text(names[1])
            await send(pages[0], "Oi, Luisa! A conversa privada já está funcionando.")
            await pages[1].get_by_role("button", name=f"Abrir conversa com {names[0]}", exact=True).click()
            await expect(pages[1].locator(".message-bubble").filter(has_text="A conversa privada já está funcionando.")).to_have_count(1)
            await send(pages[1], "Recebi, Gabriel. A mensagem chegou por aqui.")
            await expect(pages[0].locator(".message-bubble").filter(has_text="Recebi, Gabriel.")).to_have_count(1)
            check("mensagens privadas nos dois sentidos")

            await pages[0].locator("#new-conversation").click()
            await pages[0].locator("#group-tab").click()
            await pages[0].locator("#group-name").fill("Projeto de Sistemas Distribuídos")
            for index in [1, 2]:
                await pages[0].locator("#user-search").fill(usernames[index])
                await pages[0].get_by_label(f"Selecionar {names[index]}", exact=True).check()
            await pages[0].locator("#create-conversation").click()
            await expect(pages[0].locator("#conversation-name")).to_have_text("Projeto de Sistemas Distribuídos")
            group_id = await pages[0].locator(".conversation-item.active").get_attribute("data-conversation-id")
            await send(pages[0], "Pessoal, consegui separar autenticação e chat em serviços independentes.")
            for page in pages[1:]:
                await page.get_by_role("button", name="Abrir conversa com Projeto de Sistemas Distribuídos", exact=True).click()
                await expect(page.locator("#conversation-members")).to_contain_text("3 participantes")
                await expect(page.locator(".message-bubble").filter(has_text="serviços independentes.")).to_have_count(1)
            await send(pages[1], "Ótimo! Vou conferir o histórico e a entrega das mensagens nas réplicas.")
            await send(pages[2], "Vamos registrar os testes para comparar os resultados.")
            await send(pages[0], "Combinado. Depois reunimos tudo para a apresentação.")
            for page in pages:
                await expect(page.locator("article[data-message-id]")).to_have_count(4)
            check("criação de grupo e entrega aos três participantes")
            await capture(pages[0], "02_chat_desktop.png")
            await pages[0].locator("#conversation-members").click()
            await expect(pages[0].locator("#members-list .member-row")).to_have_count(3)
            await capture(pages[0], "03_participantes.png")
            await pages[0].locator("#close-members-dialog").click()

            await pages[2].set_viewport_size({"width": 390, "height": 844})
            await capture(pages[2], "04_chat_mobile.png")
            assert await pages[2].evaluate("document.documentElement.scrollWidth <= window.innerWidth"), "Layout com transbordamento horizontal no celular"
            await pages[2].locator("#back-to-list").click()
            await expect(pages[2].locator(".sidebar")).to_be_visible()
            await capture(pages[2], "05_conversas_mobile.png")
            await pages[2].get_by_role("button", name="Abrir conversa com Projeto de Sistemas Distribuídos", exact=True).click()
            check("layout responsivo em 390 px, com voltar para lista")

            xss = "<img src=x onerror=alert(1)> aparece como texto, sem executar HTML."
            await send(pages[0], xss)
            for page in pages:
                await expect(page.locator(".message-bubble").filter(has_text=xss)).to_have_count(1)
                assert await page.locator(".message-bubble img").count() == 0
            check("conteúdo HTML exibido como texto seguro")

            # A instrumentação só altera o endereço de novas tentativas no teste.
            # O cliente real continua usando sua própria lógica de reconexão.
            await pages[0].evaluate("window.__nexoTestBlockWs = true; window.__nexoTestSockets.forEach(socket => socket.close())")
            await expect(pages[0].locator("#connection-state")).to_have_text("Reconectando", timeout=10000)
            await pages[0].locator("#composer-input").fill("Mensagem guardada enquanto minha conexão estava indisponível.")
            await pages[0].locator("#send-button").click()
            pending_id = await pages[0].locator("article[data-pending-id]").get_attribute("data-pending-id")
            token = await pages[1].evaluate("sessionStorage.getItem('nexo.access_token')")
            async with httpx.AsyncClient(base_url=base_url, trust_env=False, timeout=20) as client:
                for index in range(135):
                    response = await client.post(f"/api/chat/conversations/{group_id}/messages",
                        headers={"Authorization": f"Bearer {token}"},
                        json={"content": f"Recuperação de histórico #{index + 1:03d}", "client_message_id": str(uuid.uuid4())})
                    response.raise_for_status()
                await pages[0].evaluate("window.__nexoTestBlockWs = false")
                await pages[0].locator("#reconnect-button").click()
                await expect(pages[0].locator("#connection-state")).to_have_text("Conectado", timeout=30000)
                await expect(pages[0].locator("article[data-message-id] .message-bubble").filter(has_text="Recuperação de histórico #")).to_have_count(135, timeout=30000)
                await expect(pages[0].locator("article[data-pending-id]")).to_have_count(0, timeout=15000)
                ids = await pages[0].locator("article[data-message-id]").evaluate_all("nodes => nodes.map(node => node.dataset.messageId)")
                assert len(ids) == len(set(ids)), "A interface mostrou IDs de mensagem repetidos"
                response = await client.get(f"/api/chat/conversations/{group_id}/messages?after=0&limit=200", headers={"Authorization": f"Bearer {token}"})
                response.raise_for_status()
                copies = [message for message in response.json()["messages"] if message["client_message_id"] == pending_id]
                assert len(copies) == 1, "O reenvio pendente não resultou em exatamente um registro persistido"
            check("recuperação paginada de 135 mensagens após desconexão", recovered_messages=135)
            check("mensagem pendente reconectada conserva UUID e persiste uma vez")

            if runtime_file:
                instance_text = await pages[0].locator("#server-instance").inner_text()
                instance = instance_text.removeprefix("Servidor ")
                runtime = json.loads(runtime_file.read_text(encoding="utf-8"))
                candidates = [process for process in runtime["processes"] if process["name"] == instance]
                assert len(candidates) == 1, f"Réplica {instance!r} não encontrada no runtime"
                old_pid = candidates[0]["pid"]
                started = time.monotonic()
                os.kill(old_pid, signal.SIGTERM)
                await expect(pages[0].locator("#server-instance")).not_to_have_text(instance_text, timeout=15000)
                await expect(pages[0].locator("#connection-state")).to_have_text("Conectado", timeout=30000)
                new_instance = await pages[0].locator("#server-instance").inner_text()
                assert new_instance != instance_text
                await send(pages[0], "O chat continuou após a falha de uma réplica.")
                for page in pages[1:]:
                    await expect(page.locator(".message-bubble").filter(has_text="O chat continuou após a falha de uma réplica.")).to_have_count(1, timeout=20000)
                check("reconexão automática após encerrar réplica real", original=instance, replacement=new_instance.removeprefix("Servidor "), elapsed_seconds=round(time.monotonic() - started, 3))

            await pages[2].locator("#back-to-list").click()
            await pages[2].locator("#logout-button").click()
            await expect(pages[2].locator("#auth-screen")).to_be_visible()
            assert await pages[2].evaluate("sessionStorage.getItem('nexo.access_token')") is None
            await pages[2].locator("#username").fill(usernames[2])
            await pages[2].locator("#password").fill(password)
            await pages[2].locator("#auth-submit").click()
            await expect(pages[2].locator("#chat-screen")).to_be_visible(timeout=20000)
            await pages[2].get_by_role("button", name="Abrir conversa com Projeto de Sistemas Distribuídos", exact=True).click()
            await expect(pages[2].locator("#load-older")).to_be_visible()
            await pages[2].locator("#load-older").click()
            await expect(pages[2].locator(".message-bubble").filter(has_text="consegui separar autenticação")).to_have_count(1)
            check("logout, novo login e carregamento de histórico anterior")
            assert all("token=" not in url and "access_token=" not in url for url in ws_urls)
            check("credencial ausente das URLs de WebSocket")
            # Conexões encerradas no ensaio de falha podem gerar mensagens de rede
            # do Chromium. Erros de JavaScript/CSP não são ignorados.
            meaningful = [error for error in unexpected_errors if not error.startswith("WebSocket connection to") and "Failed to load resource" not in error]
            result["console_errors"] = meaningful
            assert not meaningful, f"Erros no navegador: {meaningful}"
            check("nenhum erro de JavaScript ou de política CSP")
            await browser.close()
        result["passed"] = True
    except Exception as exc:
        result["passed"] = False
        result["error"] = repr(exc)
        result["console_errors"] = unexpected_errors
        for index, page in enumerate(pages):
            try:
                await page.screenshot(path=str(output / f"falha_pagina_{index}.png"))
            except Exception:
                pass
        raise
    finally:
        result["finished_at"] = datetime.now(timezone.utc).isoformat()
        (output / "browser_test.json").write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    return result


def parse_args():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default="http://127.0.0.1:8080")
    parser.add_argument("--output-dir", type=Path, default=ROOT / "results" / "browser")
    parser.add_argument("--runtime-file", type=Path)
    parser.add_argument("--start-local", action="store_true", help="Inicia e encerra um ambiente temporário com duas réplicas.")
    return parser.parse_args()


def main():
    args = parse_args()
    runner = None
    temp = None
    runner_log = None
    try:
        if args.start_local:
            from urllib.parse import urlparse
            temp = tempfile.TemporaryDirectory(prefix="nexo-browser-")
            data_dir = Path(temp.name)
            args.output_dir.mkdir(parents=True, exist_ok=True)
            runner_log = (args.output_dir / "runner.log").open("w", encoding="utf-8")
            port = urlparse(args.base_url).port or 8080
            runner = subprocess.Popen([sys.executable, str(ROOT / "scripts/run_local.py"), "--no-browser", "--port", str(port), "--data-dir", str(data_dir)], cwd=ROOT, stdout=runner_log, stderr=subprocess.STDOUT)
            deadline = time.monotonic() + 45
            with httpx.Client(trust_env=False, timeout=1) as client:
                while time.monotonic() < deadline:
                    if runner.poll() is not None: raise RuntimeError("O ambiente de teste não iniciou. Consulte runner.log.")
                    try:
                        if client.get(args.base_url + "/health").status_code == 200: break
                    except httpx.HTTPError: pass
                    time.sleep(.15)
                else: raise TimeoutError("O Gateway não ficou pronto em 45 segundos.")
            args.runtime_file = data_dir / "runtime.json"
        asyncio.run(run_browser_test(args.base_url, args.output_dir.resolve(), args.runtime_file))
        return 0
    finally:
        if runner and runner.poll() is None:
            runner.terminate()
            try: runner.wait(timeout=15)
            except subprocess.TimeoutExpired: runner.kill(); runner.wait()
        if runner_log: runner_log.close()
        if temp: temp.cleanup()


if __name__ == "__main__":
    raise SystemExit(main())
