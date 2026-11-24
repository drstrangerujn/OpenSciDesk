import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { describe, expect, it } from "vitest";
import { CONTRACT_GLOBAL_NAMES } from "../compat/window-exports";
import { IDENTITY_S_FIELDS, S_FIELD_META, sSignals } from "./registry";

const here = dirname(fileURLToPath(import.meta.url));
const migrationPath = join(here, "MIGRATION.md");

function backtickCell(raw: string): string | null {
  const m = raw.trim().match(/^`([^`]+)`$/);
  return m ? m[1]! : null;
}

function allMigrationRows(md: string): Array<{
  name: string;
  path: string;
  origin: string;
  line: number;
  identity: boolean;
}> {
  const rows: Array<{
    name: string;
    path: string;
    origin: string;
    line: number;
    identity: boolean;
  }> = [];
  for (const line of md.split("\n")) {
    if (!line.startsWith("| `")) continue;
    const cells = line
      .split("|")
      .slice(1, -1)
      .map((cell) => cell.trim());
    const name = backtickCell(cells[0] ?? "");
    const path = backtickCell(cells[1] ?? "");
    if (!name || !path) continue;
    rows.push({
      name,
      path,
      origin: cells[2] ?? "",
      line: Number(cells[3]),
      identity: cells[4] === "yes",
    });
  }
  return rows;
}

describe("S field migration table vs S_FIELD_META", () => {
  const migration = readFileSync(migrationPath, "utf8");

  it("diffs MIGRATION.md against S_FIELD_META (zero missing, zero extra)", () => {
    const migrationS = allMigrationRows(migration).filter((row) => row.path !== "notebook._kc");
    const migrationNames = new Set(migrationS.map((row) => row.name));
    const metaNames = S_FIELD_META.map((row) => row.name);

    const metaNotInMigration = metaNames.filter((name) => !migrationNames.has(name));
    const migrationNotInMeta = [...migrationNames].filter((name) => !metaNames.includes(name));

    expect({ metaNotInMigration, migrationNotInMeta }).toEqual({
      metaNotInMigration: [],
      migrationNotInMeta: [],
    });
    expect(new Set(metaNames).size).toBe(122);
    expect(migrationNames.size).toBe(122);
  });

  it("each MIGRATION row store path matches S_FIELD_META", () => {
    const byName = new Map(S_FIELD_META.map((row) => [row.name, row]));
    for (const row of allMigrationRows(migration)) {
      if (row.name === "_kc") {
        expect(row.path).toBe("notebook._kc");
        continue;
      }
      const meta = byName.get(row.name);
      expect(meta, row.name).toBeTruthy();
      expect(row.path).toBe(`${meta!.store}.${meta!.name}`);
      expect(row.origin, row.name).toBe(meta!.origin);
      expect(row.line, row.name).toBe(meta!.originLine);
      expect(row.identity, row.name).toBe(meta!.identity);
    }
  });

  it("every meta field has a live signal on sSignals", () => {
    for (const row of S_FIELD_META) {
      expect(sSignals[row.name], row.name).toBeTruthy();
    }
    expect(Object.keys(sSignals).sort()).toEqual(S_FIELD_META.map((row) => row.name).sort());
  });

  it("marks the three identity objects the plan names", () => {
    expect([...IDENTITY_S_FIELDS].sort()).toEqual(
      ["_timelineView", "actionTimeline", "executionQueue"].sort(),
    );
    for (const name of IDENTITY_S_FIELDS) {
      const meta = S_FIELD_META.find((row) => row.name === name);
      expect(meta?.identity, name).toBe(true);
    }
  });

  it("retains the compatibility window export list", () => {
    expect(CONTRACT_GLOBAL_NAMES.length).toBeGreaterThan(0);
  });
});
