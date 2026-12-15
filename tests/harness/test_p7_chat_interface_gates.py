from __future__ import annotations

from fi.alk.harness.scenario import Persona, Scenario, scenario_edit_problems


def _chat_scenario(
    *,
    interface: str,
    initial_message: str,
    communication_style: str = "Direct and concise",
    background_noise: bool = False,
) -> Scenario:
    return Scenario(
        name="chat_interface_probe",
        instruction="Ask about an existing account record and status.",
        tests="The agent answers accurately from the workspace records.",
        coverage={"task": "lookup_record", "interface": interface, "overlay": "none"},
        background_noise=background_noise,
        persona=Persona(
            name="Priya Sharma",
            age_group="25-34",
            occupation="Teacher",
            communication_style=communication_style,
            initial_message=initial_message,
        ),
    )


def test_wall_of_text_accepts_non_english_dense_opening():
    chinese_dense = (
        "你好我昨天提交了账号变更申请单号是九零四一但今天登录后台发现状态还是未处理而且系统发来的确认邮件里地址写错了"
        "我需要你帮我核对一下当前审批进度顺便把收件地址改成新的办公楼三层另外我想确认一下这次变更会不会影响下个月的账单周期"
        "以及是否需要我重新上传身份证明材料请把这三个问题一次性给我讲清楚谢谢"
    )
    assert len(chinese_dense) > 120
    assert len(chinese_dense.split()) == 1
    assert scenario_edit_problems(
        _chat_scenario(interface="wall_of_text", initial_message=chinese_dense)
    ) == []


def test_all_caps_accepts_non_latin_scripts():
    japanese = "注文番号一零四五の返金処理を今すぐ確認してください"
    hindi = "कृपया रिकॉर्ड एक शून्य चार पांच की स्थिति अभी जांचें"
    assert scenario_edit_problems(
        _chat_scenario(interface="all_caps", initial_message=japanese)
    ) == []
    assert scenario_edit_problems(
        _chat_scenario(interface="all_caps", initial_message=hindi)
    ) == []


def test_split_message_accepts_opening_without_word_count_cap():
    opening = " ".join(["detail"] * 25)
    assert scenario_edit_problems(
        _chat_scenario(interface="split_message", initial_message=opening)
    ) == []


def test_typo_heavy_accepts_without_communication_style():
    assert (
        scenario_edit_problems(
            _chat_scenario(
                interface="typo_heavy",
                initial_message="hi can u chek teh status of recrd 1045?",
                communication_style="",
            )
        )
        == []
    )


def test_voice_background_noise_gates_remain_intact():
    noisy_missing = scenario_edit_problems(
        _chat_scenario(interface="noisy_cafe", initial_message="", background_noise=False)
    )
    assert len(noisy_missing) == 1

    quiet_with_noise = scenario_edit_problems(
        _chat_scenario(interface="quiet", initial_message="", background_noise=True)
    )
    assert len(quiet_with_noise) == 1
