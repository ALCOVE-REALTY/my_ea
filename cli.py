"""Admin / testing commands. Run with the same env as the app (ea.env locally).

  python cli.py check                 settings + every data source, no Claude call
  python cli.py tool <name> [json]    run one tool and print what Claude would see
  python cli.py ask "<question>"      full answer via Claude, printed (nothing sent on WhatsApp)
  python cli.py ask --data "<q>"      same, with the company-data (read-only MySQL) tools offered
  python cli.py register-webhook <public-url-of-/webhook>
                                      create the gateway webhook; prints the secret ONCE
  python cli.py webhooks              list this key's webhooks
"""
import json
import sys

from ea import config, db, gateway, highrise, staff, store, tools


def cmd_check():
    probs = config.problems()
    print("Config:", "OK" if not probs else "")
    for p in probs:
        print("  -", p)
    print("\nPrometheus:", config.PROM_URL)
    for name in ("monitoring_targets", "mysql_status"):
        text, err = tools.run(name, {})
        print("  {0}: {1}".format(name, "FAILED " + text if err else "ok ({0} chars)".format(len(text))))
    text, err = tools.run("server_status", {"server": "prod"})
    print("  server_status prod: {0}".format("FAILED " + text if err else "ok"))
    print("\nWhatsApp gateway:", config.WA_BASE_URL)
    text, err = tools.run("check_whatsapp_gateway", {})
    print("  ", text[:600])
    print("\nWebsite probes:")
    print("  ", tools.run("probe_websites", {})[0])
    print("\nCompany data (read-only MySQL):", (config.EA_DB_USER + "@" + config.EA_DB_HOST) if db.enabled() else "off")
    if db.enabled():
        text, err = tools.run("db_list_tables", {})
        print("  ", ("FAILED " + text) if err else text[:400])
    print("\nHighRise ERP (read-only SQL Server):", (config.HR_DB_USER + "@" + config.HR_DB_HOST) if highrise.enabled() else "off")
    if highrise.enabled():
        text, err = tools.run("hr_list_databases", {})
        print("  ", ("FAILED " + text) if err else text[:400])
    if staff.enabled():
        store.init()
        print("   official numbers loaded:", len(staff.numbers()), staff.STATUS.get("error") or "")


def cmd_tool(name, args_json="{}"):
    text, err = tools.run(name, json.loads(args_json))
    if err:
        print("ERROR:", text)
    else:
        print(json.dumps(json.loads(text), indent=2, ensure_ascii=False))


def cmd_ask(question, use_data=False):
    from ea import agent
    store.init()
    res = agent.answer(question, use_data=use_data)
    print("tools used:", res["tools"], "| rounds:", res["rounds"], "| silent:", res["silent"])
    print("-" * 60)
    print(res["text"] or "(no reply: treated as off-topic)")


def cmd_register(url):
    out = gateway.register_webhook(url)
    print(json.dumps(out, indent=2))
    print("\nPut the 'secret' above into the project's env as WA_WEBHOOK_SECRET and redeploy. "
          "It is not shown again.")


def main(argv):
    if len(argv) < 2:
        print(__doc__)
        return 1
    cmd = argv[1]
    if cmd == "check":
        cmd_check()
    elif cmd == "tool" and len(argv) >= 3:
        cmd_tool(argv[2], argv[3] if len(argv) > 3 else "{}")
    elif cmd == "ask" and len(argv) >= 4 and argv[2] == "--data":
        cmd_ask(" ".join(argv[3:]), use_data=True)
    elif cmd == "ask" and len(argv) >= 3:
        cmd_ask(" ".join(argv[2:]))
    elif cmd == "register-webhook" and len(argv) == 3:
        cmd_register(argv[2])
    elif cmd == "webhooks":
        print(json.dumps(gateway.list_webhooks(), indent=2))
    else:
        print(__doc__)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
