import assert from "node:assert/strict";
import test from "node:test";
import { resolveFinalizeRequest } from "./precheckFinalizeRequest.ts";

test("export format participates in finalize idempotency", async () => {
  const values = new Map<string, string>();
  const storage = {
    read: (key: string) => values.get(key) ?? null,
    write: (key: string, value: string) => values.set(key, value),
  };
  const items = [{
    product_draft_id: 1,
    expected_preview_revision: 2,
    expected_result_version: "result-v1",
    overrides: {},
  }];
  const base = {
    workspaceId: "ws",
    taskId: 7,
    items,
    storageKey: "finalize",
    storage,
  };

  const dxm = await resolveFinalizeRequest({ ...base, exportFormat: "dxm" });
  const general = await resolveFinalizeRequest({ ...base, exportFormat: "general" });
  const sameGeneral = await resolveFinalizeRequest({ ...base, exportFormat: "general" });

  assert.notEqual(dxm.idempotencyKey, general.idempotencyKey);
  assert.equal(general.idempotencyKey, sameGeneral.idempotencyKey);
});
