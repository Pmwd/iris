import { useState } from "react";
import { asText } from "../format";

export interface ToolCall {
  id?: string;
  name: string;
  input: unknown;
  result?: unknown;
  isError?: boolean;
  status?: string;
  updates?: string[];
  errorMessage?: string;
}

const STATUS_LABELS: Record<string, string> = {
  running: "进行中",
  succeeded: "完成",
  failed: "失败",
  canceled: "已取消",
  denied: "已拒绝",
};

function cardStatus(call: ToolCall): string {
  if (call.status) return call.status;
  if (call.result !== undefined) return call.isError ? "failed" : "succeeded";
  return "running";
}

export function ToolCallCard({ call }: { call: ToolCall }) {
  const [open, setOpen] = useState(false);
  const status = cardStatus(call);
  const done = status !== "running";
  const failed =
    status === "failed" ||
    status === "denied" ||
    status === "canceled" ||
    Boolean(call.isError);
  const updates = call.updates ?? [];
  return (
    <div className={`tool-card${failed ? " tool-card-error" : ""}`}>
      <button type="button" className="tool-head" onClick={() => setOpen(!open)}>
        <span className="tool-icon">⚙</span>
        <span className="tool-name">{call.name || "tool"}</span>
        {done ? (
          <span className={`pill ${failed ? "pill-error" : "pill-ok"}`}>
            {STATUS_LABELS[status] ?? status}
          </span>
        ) : (
          <span className="pill pill-live">进行中</span>
        )}
        <span className="tool-chevron">{open ? "▾" : "▸"}</span>
      </button>
      {open ? (
        <div className="tool-body">
          <div className="tool-label">输入</div>
          <pre className="tool-pre">{asText(call.input)}</pre>
          {!done && updates.length ? (
            <>
              <div className="tool-label">实时输出</div>
              <pre className="tool-pre">{updates.join("")}</pre>
            </>
          ) : null}
          {done && failed ? (
            <>
              <div className="tool-label">错误</div>
              <pre className="tool-pre">
                {asText(call.result ?? call.errorMessage)}
              </pre>
            </>
          ) : done && call.result !== undefined ? (
            <>
              <div className="tool-label">结果</div>
              <pre className="tool-pre">{asText(call.result)}</pre>
            </>
          ) : null}
        </div>
      ) : null}
    </div>
  );
}
