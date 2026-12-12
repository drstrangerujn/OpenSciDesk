/**
 * Grouping of saved model profiles by actual provider + endpoint, and small
 * sanitizers for the endpoint model-selection flow.
 *
 * A profile's `provider` is a transport protocol, not a vendor: two `chatgpt`
 * profiles — one at the official endpoint, one at a private relay — are two
 * configurations with two credentials. The configured list therefore groups on
 * the pair dispatch actually routes by (the same key the batch save dedupes
 * on), so same-protocol-different-endpoint never collapses into one group.
 *
 * The collapsed line names the group after the vendor, in this order:
 * the vendor name the batch form was given (every profile of one batch is
 * named "{vendor} · {model}", so a shared first segment is that vendor's own
 * name), else the endpoint's host — an unknown third party is told apart by
 * where it lives, never by wearing OpenAI's brand — and the protocol label
 * only when the profile uses the protocol's default endpoint, where no host
 * exists to name.
 */

import { publicText } from "../scrub/scrub";
import { protocolLabelOf, type ProtocolOption } from "./models";

export type EndpointProfile = Record<string, unknown>;

export type ProfileGroup = {
  /** `provider` + normalized endpoint (or `opencode:<plan>`); stable Preact key. */
  key: string;
  provider: string;
  /** Normalized endpoint, `""` when the profile uses the protocol default. */
  endpoint: string;
  host: string;
  /** The collapsed line: vendor name, host, or protocol label. */
  label: string;
  labelSource: "vendor" | "host" | "protocol";
  /** Unified multi-protocol OpenCode tier when this card groups opencode.ai endpoints. */
  opencodePlan?: "go" | "zen";
  profiles: EndpointProfile[];
};

/** Classify an `opencode.ai` inference/zen URL into its unified subscription tier. */
export function opencodePlanOf(baseUrl: unknown): "go" | "zen" | null {
  const endpoint = endpointGroupEndpoint(baseUrl);
  if (!endpoint) return null;
  try {
    const parsed = new URL(endpoint);
    if (parsed.hostname.toLowerCase() !== "opencode.ai") return null;
    const p = parsed.pathname.toLowerCase().replace(/\/+$/, "");
    if (p.startsWith("/inference/go/") || p === "/zen/go" || p.startsWith("/zen/go/")) {
      return "go";
    }
    if (p.startsWith("/inference/") || p === "/zen" || p.startsWith("/zen/")) {
      return "zen";
    }
  } catch {
    return null;
  }
  return null;
}

/**
 * The endpoint a base URL names, the way `normalize_endpoint` compares them:
 * scheme + lowercased host + port + path, trailing slash dropped, userinfo and
 * query never part of the identity. Unparseable input stays as typed rather
 * than being invented into a value.
 */
export function endpointGroupEndpoint(baseUrl: unknown): string {
  const text = publicText(baseUrl, 300).trim().replace(/\/+$/, "");
  if (!text) return "";
  try {
    const parsed = new URL(text);
    if (!parsed.hostname) return text;
    const port = parsed.port ? `:${parsed.port}` : "";
    const path = parsed.pathname === "/" ? "" : parsed.pathname.replace(/\/+$/, "");
    return `${parsed.protocol}//${parsed.hostname.toLowerCase()}${port}${path}`;
  } catch {
    return text;
  }
}

/** Display host of a base URL, "" when it names no host. */
export function endpointHost(baseUrl: unknown): string {
  const text = publicText(baseUrl, 300).trim();
  if (!text) return "";
  try {
    const parsed = new URL(text);
    return parsed.hostname ? parsed.hostname.toLowerCase() : "";
  } catch {
    return "";
  }
}

export function profileGroupKey(provider: unknown, baseUrl: unknown): string {
  return `${String(provider || "").trim().toLowerCase()}\n${endpointGroupEndpoint(baseUrl)}`;
}

/**
 * The vendor name a batch save stamped on every profile it created
 * ("{vendor} · {model}"), when this group's names all agree on it. A bare
 * model name (no prefix was given) contributes nothing — the group then falls
 * back to the host — and disagreeing first segments (a hand-renamed profile
 * among batch rows) mean no one name speaks for the group.
 */
export function vendorPrefixOf(names: string[]): string {
  if (!names.length) return "";
  const parts = names.map((name) => {
    const segment = name.split(" · ")[0];
    return name.includes(" · ") && segment ? segment.trim() : "";
  });
  if (parts.some((part) => !part)) return "";
  return parts.every((part) => part === parts[0]) ? parts[0]! : "";
}

/**
 * Non-deleted profiles grouped by actual provider + endpoint, in the order
 * they arrive (the active profile is listed first upstream, so its group
 * leads).
 */
export function groupProfiles(
  profiles: EndpointProfile[],
  protocols: ProtocolOption[],
): ProfileGroup[] {
  const buckets: ProfileGroup[] = [];
  const byKey = new Map<string, ProfileGroup>();
  (Array.isArray(profiles) ? profiles : []).forEach((raw) => {
    if (!raw || typeof raw !== "object") return;
    const row = raw as EndpointProfile;
    if (row.deleted_at) return;
    const provider = publicText(row.provider, 64).trim().toLowerCase();
    const baseUrl = publicText(row.base_url, 300).trim();
    const ocPlan = opencodePlanOf(baseUrl);
    const key = ocPlan
      ? `opencode:${ocPlan}`
      : `${provider}\n${endpointGroupEndpoint(baseUrl)}`;
    let group = byKey.get(key);
    if (!group) {
      group = {
        key,
        provider: ocPlan ? "opencode" : provider,
        endpoint: ocPlan
          ? ocPlan === "go"
            ? "https://opencode.ai/zen/go/v1"
            : "https://opencode.ai/zen/v1"
          : endpointGroupEndpoint(baseUrl),
        host: ocPlan ? "opencode.ai" : endpointHost(baseUrl),
        label: ocPlan ? (ocPlan === "go" ? "OpenCode Go" : "OpenCode Zen") : "",
        labelSource: ocPlan ? "vendor" : "protocol",
        ...(ocPlan ? { opencodePlan: ocPlan } : {}),
        profiles: [],
      };
      byKey.set(key, group);
      buckets.push(group);
    }
    group.profiles.push(row);
  });
  buckets.forEach((group) => {
    if (group.opencodePlan) {
      return;
    }
    const vendor = vendorPrefixOf(
      group.profiles.map((row) => publicText(row.name, 200).trim()).filter(Boolean),
    );
    if (vendor) {
      group.label = vendor;
      group.labelSource = "vendor";
    } else if (group.host) {
      group.label = group.host;
      group.labelSource = "host";
    } else {
      group.label = protocolLabelOf(protocols, group.provider) || group.provider;
      group.labelSource = "protocol";
    }
  });
  return buckets;
}

/**
 * A `/model-profiles/discover` answer: the ids it named, and — when the
 * endpoint's list ran past what one discovery may read — an honest
 * `truncated` flag with the bound that stopped it. A flagged list must never
 * be presented to the user as the provider's full one.
 */
export type EndpointDiscovery = {
  models: string[];
  truncated: boolean;
  reason: string;
};

export function readDiscovery(payload: unknown): EndpointDiscovery {
  const source =
    payload && typeof payload === "object" ? (payload as Record<string, unknown>) : {};
  const models: string[] = [];
  (Array.isArray(source.models) ? source.models : []).forEach((value) => {
    if (typeof value !== "string") return;
    const model = value.trim();
    if (model && !models.includes(model)) models.push(model);
  });
  const reason =
    typeof source.truncation_reason === "string" ? source.truncation_reason : "";
  return {
    models,
    truncated: source.truncated === true,
    reason,
  };
}
