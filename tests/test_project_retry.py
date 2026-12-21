import re

from test_project_memory_cli import cli, model


def test_http_retry_rechecks_revocation_by_another_cli_before_resending(tmp_path):
    with model(lambda body, n: {"content": "收到。"}) as (url, _):
        cli(tmp_path, "/memory project enable\n今后项目的支付报表必须记录账目 PAY-RETRY-867。\n/exit\n", url=url)
        status = cli(tmp_path, "/memory project list\n/exit\n")
        identity = re.search(r"pm-[a-f0-9]{32}", status)[0]

    def respond(body, number):
        if number == 1:
            assert "已撤回" in cli(tmp_path, f"/memory project forget {identity}\n/exit\n")
            return {"_http_status": 503}
        return {"content": "已处理。"}

    with model(respond) as (url, wire):
        cli(tmp_path, "核对支付报表。\n/exit\n", url=url)
    assert len(wire) >= 2
    assert "PAY-RETRY-867" in str(wire[0]["messages"])
    assert "PAY-RETRY-867" not in str(wire[1]["messages"])


def test_recovery262_withdrawn_project_text_never_returns_in_anchor(tmp_path):
    with model(lambda body, n: {"content":"完成"}) as (url, _):
        cli(tmp_path, "/memory project enable\n今后项目的支付报表必须记录账目 PAY-RETRY-867。\n/exit\n", url=url)
        identity = re.search(r"pm-[a-f0-9]{32}", cli(tmp_path, "/memory project list\n/exit\n"))[0]
    def answer(body, n):
        if n == 1:
            assert "已撤回" in cli(tmp_path, f"/memory project forget {identity}\n/exit\n")
            return {"content":"PAY-RETRY-867","_finish":"length"}
        return {"content":"重新回答"}
    with model(answer) as (url, wire):
        cli(tmp_path, "核对支付报表。\n/exit\n", url=url)
    assert "PAY-RETRY-867" in str(wire[0])
    assert all("PAY-RETRY-867" not in str(request) for request in wire[1:])


def test_recovery262_cli_progress_never_splits_source_on_stdout(tmp_path):
    start = "public class UserService {\n    public User getUserById(Long id) {\n        return userMapper.selectById("
    answer = start + "id);\n    }\n}"

    def respond(_body, n):
        return {"content": start, "_finish": "length"} if n == 1 else {"content": answer}

    with model(respond) as (url, wire):
        output = cli(tmp_path, "", url=url, options=("请只输出 UserService 源码。",))
    assert len(wire) == 2
    assert answer in output and output.count("public class UserService") == 1
