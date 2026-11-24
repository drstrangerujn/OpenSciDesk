import { afterEach, expect, it } from "vitest";
import { dockArtifact } from "../../../stores/artifacts";
import { resetStoreFields } from "../../../stores/signal-field";
import type { ArtifactRow } from "../types";
import { artifactMetadataTarget, syncArtifactVersion } from "../cache";

afterEach(resetStoreFields);

it("drops the previous checksum when a version update has no digest", () => {
  dockArtifact.value = { id: "A", version_id: "v1", checksum: "sum1" };
  syncArtifactVersion({ id: "A", version_id: "v2" });
  expect(dockArtifact.value).toMatchObject({ version_id: "v2", checksum: null });
});

it("never promotes a checksum to an immutable version", () => {
  dockArtifact.value = { id: "A" };
  syncArtifactVersion({ id: "A", checksum: "sum1" });
  expect(artifactMetadataTarget(dockArtifact.value as ArtifactRow)).toEqual({ id: "A", checksum: "sum1" });
});
