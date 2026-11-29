"""Provider errors in plain words; the found-server card without tariff details."""
from bot.errors import detail, humanize


def test_errors():
    h = humanize
    assert h("Hetzner POST /servers → 422: unsupported location for server type").startswith("Этот тариф сейчас не")
    assert "лимит" in h("Linode POST /linode/instances → 400: You've reached a limit for the number of active services")
    assert "пробном" in h("UpCloud POST /server → 403 ZONE_FORBIDDEN_IN_TRIAL: The zone fi-hel1 is not available during trial.")
    assert "ключ API" in h("Gcore GET /v1/projects → 401: неверный API-токен (Invalid token)")
    assert "балансе" in h("Vultr POST /instances → 400: Insufficient funds")
    assert "нет свободных" in h("Google insert: ZONE_RESOURCE_POOL_EXHAUSTED")
    assert h("Лимит аккаунта: уже 3 из 3 серверов.") == "Лимит аккаунта: уже 3 из 3 серверов.", "our own words stay"
    odd = h('OVH POST network/ports → 409: {"NeutronError": {"type": "X", "message": "Something odd happened", "detail": ""}}')
    assert odd == "Провайдер ответил ошибкой: Something odd happened", odd
    assert detail("Hetzner POST /servers → 422: unsupported location for server type") == "unsupported location for server type"


def test_card():
    from bot.handlers.buy import now_text, server_card
    specs = {"tariff": "cx23", "vcpus": 2, "ram_mb": 4096, "disk_gb": 40, "os": "Ubuntu 24.04", "port": ""}
    card = server_card("1.2.3.4", "pw", "vps-a1", "🇩🇪 Фалькенштайн · fsn1", provider="hetzner", specs=specs)
    print(card)
    for part in ("🖥 <b>vps-a1</b> · Hetzner · cx23", "<blockquote>🧠 vCPU: 2\n💾 RAM: 4 ГБ\n🗄 Диск: 40 ГБ",
                 "💿 ОС: Ubuntu 24.04", "📍 Локация: 🇩🇪 Фалькенштайн · fsn1</blockquote>\n\n🔑 <b>Данные для подключения</b>",
                 "🔑 <b>Данные для подключения</b>\n<blockquote>IP: <code>1.2.3.4</code>\nЛогин: <code>root</code>\n"
                 "Пароль: <code>pw</code>\nSSH: <code>ssh root@1.2.3.4</code></blockquote>\n\n🗓 Куплен:"):
        assert part in card, part
    assert "Канал" not in card, "unknown port speed is not made up"
    assert "📶 Канал: Unlimited 1 Gbps" in server_card("1.1.1.1", "p", specs={"port": "Unlimited 1 Gbps"})
    assert len(now_text()) == 16


if __name__ == "__main__":
    test_errors()
    test_card()
    print("OK")
