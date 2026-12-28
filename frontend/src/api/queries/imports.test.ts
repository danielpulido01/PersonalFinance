import { http, HttpResponse } from "msw/http";
import { describe, expect, it } from "vitest";
import { createTestQueryClient } from "../../test/queryClient";
import { mockApi, queriesTo } from "../../test/server";
import { importDetailQuery, importHistoryQuery, importRowsQuery } from "./imports";

// All data is SYNTHETIC; no network is used.

const ID = "00000000-0000-4000-8000-0000000000e1";

describe("importRowsQuery", () => {
  it("joins the pages in order, following the cursor", async () => {
    mockApi(
      http.get(`/api/v1/imports/${ID}/rows`, ({ request }) => {
        const second = new URL(request.url).searchParams.get("cursor") === "PAGE2";
        return HttpResponse.json(
          second
            ? { items: [{ row_number: 3 }], next_cursor: null }
            : { items: [{ row_number: 1 }, { row_number: 2 }], next_cursor: "PAGE2" },
        );
      }),
    );
    const result = await createTestQueryClient().query(importRowsQuery(ID, 1));
    expect(result.rows.map((row) => row.row_number)).toEqual([1, 2, 3]);
    expect(result.truncated).toBe(false);
    expect(queriesTo(`GET /api/v1/imports/${ID}/rows`).map(String)).toEqual([
      "limit=500",
      "limit=500&cursor=PAGE2",
    ]);
  });
});

describe("the keys of the imports", () => {
  it("let the history be refreshed without the reviews, and a revision has its own rows", async () => {
    const client = createTestQueryClient();
    const keys = [
      importHistoryQuery().queryKey,
      importDetailQuery(ID).queryKey,
      importRowsQuery(ID, 1).queryKey,
      importRowsQuery(ID, 2).queryKey,
    ];
    for (const queryKey of keys) client.getQueryCache().build(client, { queryKey });
    const stale = () => keys.map((key) => client.getQueryState(key)?.isInvalidated);
    expect(client.getQueryCache().getAll()).toHaveLength(keys.length);

    await client.invalidateQueries({ queryKey: importHistoryQuery().queryKey });
    expect(stale()).toEqual([true, false, false, false]);
    await client.invalidateQueries({ queryKey: ["imports"] });
    expect(stale()).toEqual([true, true, true, true]);
  });
});
