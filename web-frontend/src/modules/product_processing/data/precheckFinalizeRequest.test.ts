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

test("QC acceptance changes finalize payload and invalidates cached requests", async () => {
  const values = new Map<string, string>();
  const params = {
    workspaceId: "ws",
    taskId: 7,
    exportFormat: "dxm",
    storageKey: "qc-finalize",
    storage: {
      read: (key: string) => values.get(key) ?? null,
      write: (key: string, value: string) => values.set(key, value),
    },
  };
  const item = {
    product_draft_id: 1,
    expected_preview_revision: 2,
    expected_result_version: "result-v1",
  };
  const empty = [{ ...item, overrides: { qc_user_accepted_asset_ids: [] as string[] } }];
  const initial = await resolveFinalizeRequest({ ...params, items: empty });
  const acceptedItems = [{ ...item, overrides: { qc_user_accepted_asset_ids: ["qc-a"] } }];
  const accepted = await resolveFinalizeRequest({ ...params, items: acceptedItems });
  assert.notEqual(initial.idempotencyKey, accepted.idempotencyKey);
  assert.deepEqual(accepted.items, acceptedItems);
  const repeated = await resolveFinalizeRequest({ ...params, items: acceptedItems });
  assert.equal(repeated.idempotencyKey, accepted.idempotencyKey);
  const revoked = await resolveFinalizeRequest({ ...params, items: empty });
  assert.deepEqual(revoked.items, empty);
  assert.notEqual(revoked.idempotencyKey, accepted.idempotencyKey);
});
