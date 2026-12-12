import { describe, expect, it } from "vitest";

import {
  endpointGroupEndpoint,
  endpointHost,
  groupProfiles,
  opencodePlanOf,
  readDiscovery,
  vendorPrefixOf,
} from "./endpoint-groups";
import { modelProtocolOptions } from "./models";

const protocols = modelProtocolOptions(["chatgpt", "claude", "ollama"]);

describe("endpointGroupEndpoint", () => {
  it("is the same identity for two spellings of one endpoint", () => {
    expect(endpointGroupEndpoint("https://Relay.example/v1/")).toBe(
      "https://relay.example/v1",
    );
    expect(endpointGroupEndpoint("https://relay.example/v1")).toBe(
      "https://relay.example/v1",
    );
  });

  it("keeps distinct paths and ports distinct", () => {
    expect(endpointGroupEndpoint("https://relay.example/v2")).toBe(
      "https://relay.example/v2",
    );
    expect(endpointGroupEndpoint("http://127.0.0.1:11434/v1")).toBe(
      "http://127.0.0.1:11434/v1",
    );
    expect(endpointGroupEndpoint("https://relay.example:8443/v1")).toBe(
      "https://relay.example:8443/v1",
    );
  });

  it("drops userinfo and query from the identity", () => {
    expect(endpointGroupEndpoint("https://user:pw@relay.example/v1?key=1")).toBe(
      "https://relay.example/v1",
    );
  });

  it("is empty for an empty base URL (the protocol default endpoint)", () => {
    expect(endpointGroupEndpoint("")).toBe("");
    expect(endpointGroupEndpoint(null)).toBe("");
  });
});

describe("groupProfiles", () => {
  it("groups by actual endpoint, not by protocol alone", () => {
    const groups = groupProfiles(
      [
        { id: "a", provider: "chatgpt", base_url: "https://api.openai.example/v1", model: "m" },
        { id: "b", provider: "chatgpt", base_url: "https://relay.example/v1", model: "m" },
        { id: "c", provider: "chatgpt", base_url: "https://relay.example/v1/", model: "m2" },
      ],
      protocols,
    );
    expect(groups).toHaveLength(2);
    expect(groups[0]!.profiles.map((p) => p.id)).toEqual(["a"]);
    expect(groups[1]!.profiles.map((p) => p.id)).toEqual(["b", "c"]);
  });

  it("names a batch-saved group after the vendor name the form was given", () => {
    const groups = groupProfiles(
      [
        { id: "a", provider: "chatgpt", base_url: "https://relay.example/v1", name: "中科大代理 · m-a" },
        { id: "b", provider: "chatgpt", base_url: "https://relay.example/v1", name: "中科大代理 · m-b" },
      ],
      protocols,
    );
    expect(groups[0]!.label).toBe("中科大代理");
    expect(groups[0]!.labelSource).toBe("vendor");
  });

  it("names an unknown third party by its host, never by a borrowed brand", () => {
    const groups = groupProfiles(
      [
        { id: "a", provider: "chatgpt", base_url: "https://relay.example/v1", name: "m-a" },
        { id: "b", provider: "chatgpt", base_url: "https://relay.example/v1", name: "m-b" },
      ],
      protocols,
    );
    expect(groups[0]!.label).toBe("relay.example");
    expect(groups[0]!.labelSource).toBe("host");
    expect(groups[0]!.label).not.toMatch(/openai/i);
  });

  it("disaggregates when one profile's name breaks the shared prefix", () => {
    const groups = groupProfiles(
      [
        { id: "a", provider: "chatgpt", base_url: "https://relay.example/v1", name: "Vendor · m-a" },
        { id: "b", provider: "chatgpt", base_url: "https://relay.example/v1", name: "renamed by hand" },
      ],
      protocols,
    );
    expect(groups[0]!.labelSource).toBe("host");
  });

  it("falls back to the protocol label only for the protocol-default endpoint", () => {
    const groups = groupProfiles(
      [{ id: "a", provider: "ollama", base_url: "", name: "llama3" }],
      protocols,
    );
    expect(groups[0]!.label).toContain("Ollama");
    expect(groups[0]!.labelSource).toBe("protocol");
  });

  it("keeps the protocol-default endpoint as its own group", () => {
    const groups = groupProfiles(
      [
        { id: "a", provider: "ollama", base_url: "", model: "llama3" },
        { id: "b", provider: "ollama", base_url: "http://127.0.0.1:11434/v1", model: "llama3" },
      ],
      protocols,
    );
    expect(groups).toHaveLength(2);
    expect(groups[0]!.endpoint).toBe("");
  });

  it("skips tombstoned profiles and malformed rows", () => {
    const groups = groupProfiles(
      [
        { id: "a", provider: "chatgpt", base_url: "https://relay.example/v1", deleted_at: 1 },
        null,
        { id: "b", provider: "chatgpt", base_url: "https://relay.example/v1" },
      ] as unknown as Record<string, unknown>[],
      protocols,
    );
    expect(groups).toHaveLength(1);
    expect(groups[0]!.profiles.map((p) => p.id)).toEqual(["b"]);
  });

  it("keeps first-seen group order so the active profile's group leads", () => {
    const groups = groupProfiles(
      [
        { id: "active", provider: "claude", base_url: "https://claude.example/v1" },
        { id: "other", provider: "chatgpt", base_url: "https://relay.example/v1" },
        { id: "more", provider: "claude", base_url: "https://claude.example/v1" },
      ],
      protocols,
    );
    expect(groups.map((g) => g.provider)).toEqual(["claude", "chatgpt"]);
  });

  it("unifies multi-protocol OpenCode Go endpoints into one subscription card and separates Zen", () => {
    expect(opencodePlanOf("https://opencode.ai/inference/go/openai/v1")).toBe("go");
    expect(opencodePlanOf("https://opencode.ai/inference/go/anthropic/v1")).toBe("go");
    expect(opencodePlanOf("https://opencode.ai/inference/go/google/v1beta")).toBe("go");
    expect(opencodePlanOf("https://opencode.ai/inference/openai/v1")).toBe("zen");
    expect(opencodePlanOf("https://api.commandcode.ai/provider/v1")).toBeNull();

    const groups = groupProfiles(
      [
        { id: "g1", provider: "chatgpt", base_url: "https://opencode.ai/inference/go/openai/v1", name: "OpenCode Go · deepseek-v4.1-flash" },
        { id: "g2", provider: "openai_responses", base_url: "https://opencode.ai/inference/go/openai/v1", name: "OpenCode Go · gpt-6-luna" },
        { id: "g3", provider: "claude", base_url: "https://opencode.ai/inference/go/anthropic/v1", name: "OpenCode Go · claude-haiku-5-5" },
        { id: "g4", provider: "gemini", base_url: "https://opencode.ai/inference/go/google/v1beta", name: "OpenCode Go · gemini-4-argon" },
        { id: "z1", provider: "chatgpt", base_url: "https://opencode.ai/inference/openai/v1", name: "OpenCode Zen · glm-5.3" },
      ],
      protocols,
    );
    expect(groups).toHaveLength(2);
    expect(groups[0]!.key).toBe("opencode:go");
    expect(groups[0]!.label).toBe("OpenCode Go");
    expect(groups[0]!.opencodePlan).toBe("go");
    expect(groups[0]!.profiles.map((p) => p.id)).toEqual(["g1", "g2", "g3", "g4"]);
    expect(groups[1]!.key).toBe("opencode:zen");
    expect(groups[1]!.label).toBe("OpenCode Zen");
    expect(groups[1]!.profiles.map((p) => p.id)).toEqual(["z1"]);
  });
});

describe("vendorPrefixOf", () => {
  it("reads the shared first segment of batch-named profiles", () => {
    expect(vendorPrefixOf(["V · m-a", "V · m-b"])).toBe("V");
    expect(vendorPrefixOf(["V · m-a"])).toBe("V");
  });

  it("refuses bare names and disagreeing prefixes", () => {
    expect(vendorPrefixOf(["m-a", "m-b"])).toBe("");
    expect(vendorPrefixOf(["V · m-a", "m-b"])).toBe("");
    expect(vendorPrefixOf(["V · m-a", "W · m-b"])).toBe("");
    expect(vendorPrefixOf([])).toBe("");
  });
});

describe("endpointHost", () => {
  it("reads the host and stays empty without one", () => {
    expect(endpointHost("https://Relay.example:8443/v1")).toBe("relay.example");
    expect(endpointHost("not a url")).toBe("");
    expect(endpointHost("")).toBe("");
  });
});

describe("readDiscovery", () => {
  it("reads ids and the truncation flag", () => {
    expect(
      readDiscovery({
        models: [" m-a ", "m-a", 3, null, "m-b", ""],
        truncated: true,
        truncation_reason: "page_budget",
      }),
    ).toEqual({ models: ["m-a", "m-b"], truncated: true, reason: "page_budget" });
  });

  it("treats a complete answer as complete", () => {
    expect(readDiscovery({ models: ["m-a"], truncated: false, truncation_reason: "" })).toEqual({
      models: ["m-a"],
      truncated: false,
      reason: "",
    });
  });

  it("accepts nothing from a malformed payload", () => {
    expect(readDiscovery(null)).toEqual({ models: [], truncated: false, reason: "" });
    expect(readDiscovery({ models: "m-a" })).toEqual({ models: [], truncated: false, reason: "" });
  });
});
