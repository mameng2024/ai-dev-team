"use strict";
/* Shared UI vocabulary: one place for statuses, roles, jobs and acceptance words.

   Pages load this before their own script (like theme.js) and read AIDT.label(kind, key).
   Keep the wording here, not in each page: the same status must read the same on the
   board, the app and the settings page. Unknown keys fall back to the raw value so a new
   backend status still renders before this file learns about it. */
(function () {
  var WORDS = {
    status: {
      PENDING: "等待依赖", READY: "就绪", ASSIGNED: "已分配", RUNNING: "开发中",
      TESTING: "测试中", REVIEWING: "审核中", REWORK: "返工", MERGE_QUEUED: "待合并",
      MERGED: "已合并", COMPLETED: "完成", BLOCKED: "阻塞", FAILED: "失败",
      CANCELLED: "已关闭"
    },
    job: { running: "进行中", succeeded: "完成", failed: "失败", stopped: "已停止" },
    call: {
      OK: "成功", INVALID: "格式不对", ERROR: "出错", FAILED: "失败", TIMEOUT: "超时",
      RUNNING: "进行中", STALE: "已中断"
    },
    review: { PASS: "通过", REWORK: "返工", BLOCKED: "阻塞" },
    role: {
      manager: "经理 Manager", architect: "架构师 Architect", developer: "开发 Developer",
      reviewer: "审核 Reviewer"
    },
    roleHint: {
      MANAGER: "经理 · 拆需求/排优先级", ARCHITECT: "架构师 · 设计/拆任务",
      /* DEVELOPER stays executor-neutral here: the settings page appends
         the executor ("经 OpenCode" / "经 oh-my-pi" / …) for the agent's
         current executor (v10.20 — the old text hard-coded OpenCode even
         when the agent ran through omp or direct). */
      DEVELOPER: "开发 · 写代码", REVIEWER: "审核 · 独立审核，有否决权"
    },
    acceptance: {
      NO_PLAN: "还没有保存的规划", IN_PROGRESS: "任务还没全部完成",
      NEEDS_MANAGER_CHECK: "可以开始 Manager 验收", GAPS: "Manager 发现缺口",
      AWAITING_HUMAN: "等你人工验收", APPROVED: "你已验收通过", REJECTED: "你已打回",
      ERROR: "读取验收状态出错"
    },
    criterion: { met: "通过", unmet: "未通过", needs_human: "需你判断" },
    decidedBy: { program: "程序判定", manager: "Manager 判断", guardrail: "规则兜底", "reviewer+program": "审核+程序判定" },
    testCause: {
      missing_key: "缺少 API Key", auth: "API Key 无效", model_not_found: "模型不存在",
      rate_limit: "限流 / 服务暂不可用", endpoint: "连不上 API Base", other: "调用失败"
    }
  };
  var COLORS = { met: "var(--green)", unmet: "var(--red)", needs_human: "var(--warn)" };

  function label(kind, key) {
    var group = WORDS[kind] || {};
    return group[key] || key || "";
  }

  window.AIDT = window.AIDT || {};
  window.AIDT.label = label;
  window.AIDT.words = WORDS;
  window.AIDT.colors = COLORS;
})();
