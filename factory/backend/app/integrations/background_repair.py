"""Evidence-based catalogue for the shared repair entry; never grants authorization.

IDs describe verified historical failure classes. The execution plan remains the
authority: matching a label or message alone cannot make a retry permissible.
"""

AUTH_ERRORS = {"EXTERNAL_TASK_NOT_AUTHORIZED", "EXTERNAL_AUTHORIZATION_REQUIRED", "EXTERNAL_BUDGET_EXHAUSTED"}


def matched_repair(plan):
    action, code = plan.get("action"), plan.get("error_code")
    if plan.get("status") in {"RUNNING", "BLOCKED"}:
        match = ("BG-SAFETY-HOLD", "执行中或任务已停止", "保持当前任务，禁止并行恢复")
    elif action == "RECOVER_EXPLICIT_BG10_IMAGE":
        match = ("BG-EXPLICIT-RETRY-IMAGE-HISTORY", "发送后历史列表变化导致图片回执未登记", "核验原发送锚点和唯一新图片，只读取、下载并登记原结果，不再发送提示词")
    elif action == "RESUME_EXPLICIT_BG10_GUARD":
        match = ("BG-EXPLICIT-RETRY-GUARD-LOCK", "背景记录核对误判数据库锁等待", "核验第二次零发送记录与原请求，等待数据库释放后按已修复策略继续同一执行，保留单次发送限制")
    elif action == "RESUME_EXPLICIT_BG10_PREFLIGHT":
        match = ("BG-EXPLICIT-RETRY-PREFLIGHT-LOCK", "发送前数据库锁定", "归档零发送故障，等待数据库释放后复用同一请求与费用预留继续，保留单次发送限制")
    elif action == "RETRY_EXPLICIT_BG10_ONCE":
        match = ("BG-RPA-EXPLICIT-RISK-ONCE", "网络结果未知后的单次授权重试", "保留原请求与费用记录，独立提交一次；新图片核验后继续原批次，结果未知不重发")
    elif plan.get("dependency_repair") or action in {"RESTORE_BACKGROUND_DEPENDENCY", "RESTORE_RPA_PROBE_ONLY"}:
        match = ("BG-RPA-CONSUMER", "影刀消费者未运行或未连接固定对话", "启动 Factory 主流程并核验无付费探针")
    elif action == "RECOVER_BOUND_BACKGROUND" and plan.get("download_proof", {}).get("acknowledged_browser_frame_error"):
        match = ("BG-RPA-ACK-BROWSER-FRAME", "提示词发送成功后浏览器页面报错", "只读打开固定对话，核验并下载原提交轮次的唯一图片，继续原批次合成")
    elif (action == "RECOVER_BOUND_BACKGROUND"
            and plan.get("download_proof", {}).get("late_bound_image_recovery")):
        match = ("BG-RPA-GALLERY-LOAD", "原生成图片加载或下载未完成", "核验原提交回执，只读重新加载固定对话并定位原图；下载验证后继续原批次，不重新生成")
    elif plan.get("download_proof", {}).get("lookup_only"):
        match = ("BG-RPA-PREVIEW-WINDOW", "图片预览点击找不到窗口", "只核对已提交提示词的唯一图片并直接下载，不重复发送")
    elif plan.get("download_proof", {}).get("system_send_recovery"):
        match = ("BG-RPA-WINDOW-SEND", "影刀模拟点击找不到窗口", "复用当前草稿，通过网页点击继续原票据并核验发送回执")
    elif action == "REARM_EMPTY_HISTORY":
        match = ("BG-RPA-EMPTY-HISTORY", "对话历史未加载，误判为未知请求", "核实输入前失败，保留原记录并复用原票据续跑；同类故障自动匹配修复")
    elif action == "REARM_APPROVED_HISTORY":
        match = ("BG-RPA-APPROVED-RETRY", "已授权原票据恢复", "归档输入前失败回执，复用原票据和费用预留继续")
    elif action == "DIAGNOSE_SYSTEM_HISTORY_HOLD":
        match = ("BG-RPA-HISTORY-HOLD", "固定对话历史未确认", "一键核验原回执并保留原票据；历史不明时禁止重新发送")
    elif code == "UNKNOWN_EXTERNAL_REQUEST":
        if action == "RECOVER_BOUND_BACKGROUND":
            match = ("BG-BOUND-IMAGE-DOWNLOAD", "原图片已核验但未登记合成", "复用已验证的原图片，归档未知状态并继续登记与合成，不重新生成")
        else:
            match = ("BG-UNKNOWN-REQUEST", "外部请求结果未知", "核对已有结果，禁止重复提交")
    elif code == "TENCENT_SYNC_UNCONFIRMED":
        match = ("BG-PROMPT-SYNC", "提示词已保存但表格同步超时", "核验20条真实提示词并继续背景，不重新调用模型")
    elif action == "RESTORE_EXTERNAL_WAIT":
        match = ("BG-AUTH-RECEIPT", "授权等待回执与续跑脱节", "核验原回执与当前任务许可，条件满足后继续原阶段")
    elif action == "RESUME_PERSON_SERIAL_QUEUE":
        match = ("BG-SERIAL-AUTH-WAIT", "串行队列等待任务许可", "核验许可并唤醒同一队列，保留历史和未知请求")
    elif code in AUTH_ERRORS:
        match = ("BG-AUTH-SCOPE", "当前任务的费用许可未就绪", "重新核验本任务许可；就绪后继续原阶段")
    elif action == "RESTORE_APPROVED_FIRST_REVIEW":
        match = ("BG-APPROVED-QC-HANDOFF", "首片已通过但旧人物质检阻断续跑", "核验原审核与原媒体，补齐首片检查点并继续；保留 AI 失败记录")
    elif action == "CONTINUE_APPROVED_BACKGROUNDS":
        match = ("BG-APPROVED-HANDOFF", "首条批准后剩余背景未续跑", "复用已批准母资产，串行继续缺失编号")
    elif action == "OPEN_PERSON_SERIAL_QUEUE":
        match = ("BG-MANUAL-PERSON-ACCEPTED", "人物已由本人采纳", "保留 AI 失败记录，自动排队并使用一键修复处理等待")
    elif action == "RECOVER_BOUND_BACKGROUND" and plan.get("download_proof", {}).get("system_presubmit"):
        match = ("BG-RPA-SYSTEM-PRESUBMIT", "影刀连接系统页面导致发送前失败", "核验原票据及固定对话，复用原费用预留并安全续跑")
    elif action == "RECOVER_BOUND_BACKGROUND" and plan.get("download_proof", {}).get("send_ready"):
        match = ("BG-SEND-CONTROL-WAIT", "首次发送前控件尚未就绪", "核对原草稿与未提交历史，等待发送控件后继续同一票据")
    elif action == "RECOVER_BOUND_BACKGROUND":
        match = ("BG-BOUND-IMAGE-DOWNLOAD", "原图片查看器下载失败且资产未登记", "核验原提示词与唯一图片，恢复原票据下载并继续登记合成")
    elif action == "RECOVER_SAVED_BACKGROUND_STATE":
        match = ("BG-SAVED-RECEIPT", "后台中断后本地结果未登记", "校验并登记原任务回执，不重新生成")
    elif action == "RETRY_EXISTING_BACKGROUND_LOCAL_VALIDATION":
        match = ("BG-ADOPTION-LEDGER-APPROVAL-DOC", "授权目录混有审批文件导致背景登记失败", "只重新校验目标授权账本和已捕获图片，不重新导出或生成")
    elif action == "RESUME_ADOPTED_SOURCE_REVIEW":
        match = ("BG-ADOPTED-SOURCE-UNKNOWN", "已采纳背景的历史请求误阻断原片审核", "核验已采纳背景和原审核，复用原批次与现有图片继续合成")
    elif action == "RECOVER_COMPOSITION_CLOCK":
        match = ("BG-COMPOSITION-CLOCK", "分段时长舍入导致合成时间戳重复", "复用完整已渲染分段，仅在新输出修复时间戳；核验画面逐包与音频一致后继续原批次")
    elif action == "RETRY_LOCAL_STAGE":
        match = ("BG-LOCAL-INTERRUPTION", "本地渲染进程被中止", "复用核验输入，创建新版本")
    elif action == "OPEN_REVIEW":
        match = ("BG-QUALITY-REVIEW", "真实画面质量异常", "保留异常区间，进入人工审核与局部修复")
    elif action == "CONFIRM_EXTERNAL":
        match = ("BG-EXTERNAL-RECEIPT", "外部结果未登记或身份待确认", "核验已保存提示词与背景，复用现有结果")
    else:
        match = ("BG-NO-MATCH", "没有可自动执行的历史修复", "保留证据；未知故障不盲目重试")
    return {**plan, "known_bug_id": match[0], "known_bug_title": match[1],
            "repair_strategy": match[2], "repair_catalog_version": 1}
