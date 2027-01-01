// @vitest-environment jsdom
import { render } from "preact";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { setLang } from "../../i18n/runtime";
import {
  classifyExportError,
  createExport,
  exportBundle,
  exportHtml,
  exportRepro,
  getExportFile,
  listProjectExports,
  runExportPreflight,
  type PreflightResult,
} from "./api";
import { exportCopyKeys } from "./copy";
import { ExportDialog } from "./dialog";

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function preflightPayload(overrides: Partial<PreflightResult> = {}): PreflightResult {
  return {
    preflight_sha256: "c".repeat(64),
    hits: [
      {
        file: "notes.md",
        offset: 12,
        length: 10,
        rule: "email_address",
        action: "redact",
        preview: "a***@ex.org",
        value_sha256: "d".repeat(64),
      },
    ],
    counts: { redact: 1 },
    not_scanned: ["figure.png"],
    open_findings: [],
    ...overrides,
  };
}

describe("export v2 API & copy", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("has full EN/ZH copy key parity", () => {
    const keys = exportCopyKeys();
    expect(keys.en).toEqual(keys.zh);
  });

  it("calls preflight, export/repro, export/html, export/bundle, exports, file, and project list", async () => {
    const calls: Array<{ url: string; method: string; csrf: string | null }> = [];
    const fetchMock = vi.fn(async (input: string, init?: RequestInit) => {
      const headers = new Headers(init?.headers);
      calls.push({
        url: input,
        method: init?.method ?? "GET",
        csrf: headers.get("X-OSD"),
      });
      if (input === "/v2/exports/preflight") return jsonResponse(preflightPayload());
      if (input === "/v2/exports") {
        return jsonResponse(
          { id: "exp_1", format: "zip", file_sha256: "e".repeat(64), size: 128 },
          201,
        );
      }
      if (input === "/v2/projects/proj_1/exports") {
        return jsonResponse({ items: [], next: null });
      }
      return new Response("binary-data", {
        status: 200,
        headers: {
          "Content-Type": "application/zip",
          "Content-Disposition": 'attachment; filename="bundle.zip"',
          "X-Export-Id": "exp_1",
          "X-Export-Sha256": "e".repeat(64),
          "X-Preflight-Sha256": "c".repeat(64),
        },
      });
    });

    const pf = await runExportPreflight(
      { formats: ["zip"], session_id: "sess_1" },
      { fetchImpl: fetchMock },
    );
    expect(pf.preflight_sha256).toBe("c".repeat(64));

    const repro = await exportRepro("sess_1", { format: "py" }, { fetchImpl: fetchMock });
    expect(repro.filename).toBe("bundle.zip");

    await exportHtml("sess_1", { preflight_sha256: pf.preflight_sha256 }, { fetchImpl: fetchMock });
    await exportBundle(
      "sess_1",
      { preflight_sha256: pf.preflight_sha256, include_inputs: true },
      { fetchImpl: fetchMock },
    );
    const created = await createExport(
      { spec: { formats: ["zip"], session_id: "sess_1" }, preflight_sha256: pf.preflight_sha256 },
      { fetchImpl: fetchMock },
    );
    expect(created.id).toBe("exp_1");
    await getExportFile("exp_1", { fetchImpl: fetchMock });
    await listProjectExports("proj_1", { fetchImpl: fetchMock });

    expect(calls.map((c) => [c.method, c.url, c.csrf])).toEqual([
      ["POST", "/v2/exports/preflight", "1"],
      ["POST", "/v2/sessions/sess_1/export/repro", "1"],
      ["POST", "/v2/sessions/sess_1/export/html", "1"],
      ["POST", "/v2/sessions/sess_1/export/bundle", "1"],
      ["POST", "/v2/exports", "1"],
      ["GET", "/v2/exports/exp_1/file", null],
      ["GET", "/v2/projects/proj_1/exports", null],
    ]);
  });

  it("classifies 409 preflight_stale and 409 export_blocked", async () => {
    const staleFetch = vi.fn(async () =>
      jsonResponse(
        {
          error: {
            code: "preflight_stale",
            message: "Changed",
            detail: { expected: "f".repeat(64) },
          },
        },
        409,
      ),
    );
    let err: unknown;
    try {
      await exportHtml("sess_1", { preflight_sha256: "a".repeat(64) }, { fetchImpl: staleFetch });
    } catch (e) {
      err = e;
    }
    expect(classifyExportError(err)).toMatchObject({
      kind: "preflight_stale",
      expectedSha: "f".repeat(64),
    });

    const blockedFetch = vi.fn(async () =>
      jsonResponse(
        {
          error: {
            code: "export_blocked",
            message: "Blocked",
            detail: { block_count: 2 },
          },
        },
        409,
      ),
    );
    try {
      await exportBundle("sess_1", { preflight_sha256: "a".repeat(64) }, { fetchImpl: blockedFetch });
    } catch (e) {
      err = e;
    }
    expect(classifyExportError(err)).toMatchObject({
      kind: "export_blocked",
      blockCount: 2,
    });
  });
});

describe("ExportDialog", () => {
  let host: HTMLDivElement;

  beforeEach(async () => {
    await setLang("en");
    host = document.createElement("div");
    document.body.appendChild(host);
  });

  afterEach(() => {
    render(null, host);
    host.remove();
    vi.unstubAllGlobals();
  });

  it("runs preflight, lets user keep a redact hit, and handles preflight_stale cleanly", async () => {
    const exportBodies: unknown[] = [];
    let staleOnce = true;
    const onDownloaded = vi.fn();

    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: string, init?: RequestInit) => {
        if (input === "/v2/projects/proj_1/exports") {
          return jsonResponse({ items: [], next: null });
        }
        if (input === "/v2/exports/preflight") {
          return jsonResponse(preflightPayload());
        }
        if (input === "/v2/sessions/sess_1/export/bundle") {
          exportBodies.push(JSON.parse(String(init?.body)));
          if (staleOnce) {
            staleOnce = false;
            return jsonResponse(
              { error: { code: "preflight_stale", message: "Stale" } },
              409,
            );
          }
          return new Response("zipbytes", {
            status: 200,
            headers: {
              "Content-Type": "application/zip",
              "Content-Disposition": 'attachment; filename="analysis.zip"',
            },
          });
        }
        return jsonResponse({});
      }),
    );

    render(
      <ExportDialog
        sessionId="sess_1"
        projectId="proj_1"
        onDownloaded={onDownloaded}
      />,
      host,
    );

    (host.querySelector(".exp-preflight-btn") as HTMLButtonElement).click();
    await vi.waitFor(() => expect(host.querySelector(".exp-hit")).not.toBeNull());

    (host.querySelector(".exp-keep-btn") as HTMLButtonElement).click();
    await vi.waitFor(() =>
      expect(host.querySelector(".exp-keep-btn")?.textContent).toContain("Redact"),
    );
    (host.querySelector(".exp-export-btn") as HTMLButtonElement).click();
    await vi.waitFor(() =>
      expect(host.querySelector(".exp-error-preflight_stale")).not.toBeNull(),
    );
    expect(exportBodies[0]).toMatchObject({
      preflight_sha256: "c".repeat(64),
      keep: [["notes.md", 12]],
    });

    (host.querySelector(".exp-rerun-btn") as HTMLButtonElement).click();
    await vi.waitFor(() => expect(host.querySelector(".exp-error-preflight_stale")).toBeNull());

    (host.querySelector(".exp-export-btn") as HTMLButtonElement).click();
    await vi.waitFor(() => expect(onDownloaded).toHaveBeenCalledTimes(1));
  });
});
