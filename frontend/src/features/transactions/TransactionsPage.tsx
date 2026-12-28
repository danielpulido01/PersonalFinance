import { useMemo, useState, type SyntheticEvent } from "react";
import { queryState } from "../../shared/asyncState";
import { errorText } from "../../shared/errors";
import { QueryContent } from "../../shared/ui/QuerySection";
import { Amount } from "../../shared/ui/values";
import {
  useAccounts,
  useApplySuggestions,
  useCategories,
  useCategorize,
  useReview,
  type CategoryRead,
  type ReviewFilters,
  type ReviewItem,
} from "./api";
import { LineageDrawer } from "./LineageDrawer";

const STATUS_LABELS: Record<ReviewItem["review_status"], string | null> = {
  manual: "Manual",
  categorized: "Confirmed",
  suggested: "Suggested",
  uncategorized: "Needs review",
  unbooked: "Not booked",
  not_categorizable: null, // the row says why instead
};

const CHANGED = "This transaction changed. The list was reloaded; check it and try again.";

function ReviewRow({
  item,
  categories,
  onLineage,
}: {
  item: ReviewItem;
  categories: CategoryRead[];
  onLineage: (eventId: string) => void;
}) {
  const categorize = useCategorize();
  const [override, setOverride] = useState("");
  const statusLabel = STATUS_LABELS[item.review_status];
  const submit = (categoryId: string) => {
    categorize.mutate({
      eventId: item.event_id,
      categoryId,
      expectedEntryId: item.entry_id,
    });
  };
  return (
    <tr>
      <td>{item.booked_date}</td>
      <td>
        <div className="payee">{item.description ?? "—"}</div>
        <div className="muted">{item.account_label}</div>
      </td>
      <td className="num">
        <Amount value={item.amount} currency={item.currency} />
      </td>
      <td>
        {item.category_path ?? (
          <span className="muted">{item.can_categorize ? "Uncategorized" : "No category"}</span>
        )}
        {statusLabel && (
          <>
            {" "}
            <span className={`badge badge-${item.review_status}`}>{statusLabel}</span>
          </>
        )}
        {item.transfer_status && (
          <>
            {" "}
            <span className="badge">Transfer {item.transfer_status}</span>
          </>
        )}
      </td>
      <td>
        {!item.can_categorize ? (
          <div className="muted reason">{item.cannot_categorize_reason}</div>
        ) : item.suggestion ? (
          <>
            <div>{item.suggestion.category_path ?? "Unknown category"}</div>
            <div className="muted reason">{item.suggestion.reason}</div>
          </>
        ) : (
          <span className="muted">No rule matched</span>
        )}
      </td>
      <td>
        <div className="row-actions">
          {item.can_categorize && item.suggestion && item.review_status === "suggested" && (
            <button
              type="button"
              className="btn-primary"
              disabled={categorize.isPending}
              onClick={() => {
                if (item.suggestion) submit(item.suggestion.category_id);
              }}
            >
              Accept
            </button>
          )}
          {item.can_categorize && (
            <span className="inline-form">
              <label>
                <span className="visually-hidden">Override category for {item.description}</span>
                <select
                  value={override}
                  onChange={(e) => {
                    setOverride(e.target.value);
                  }}
                >
                  <option value="">Override…</option>
                  {categories.map((c) => (
                    <option key={c.id} value={c.id}>
                      {c.path}
                    </option>
                  ))}
                </select>
              </label>
              <button
                type="button"
                disabled={!override || categorize.isPending}
                onClick={() => {
                  submit(override);
                }}
              >
                Set
              </button>
            </span>
          )}
          <button
            type="button"
            className="btn-quiet"
            onClick={() => {
              onLineage(item.event_id);
            }}
          >
            Lineage
          </button>
        </div>
        {categorize.isError && (
          <div role="alert" className="error">
            {errorText(categorize.error, { byCode: { revision_conflict: CHANGED } })}
          </div>
        )}
      </td>
    </tr>
  );
}

export function TransactionsPage() {
  const [draft, setDraft] = useState<ReviewFilters>({});
  const [filters, setFilters] = useState<ReviewFilters>({});
  const [lineageId, setLineageId] = useState<string | null>(null);
  const review = useReview(filters);
  const categories = useCategories();
  const accounts = useAccounts();
  const apply = useApplySuggestions();

  const categoryList = useMemo(() => categories.data ?? [], [categories.data]);
  const byId = useMemo(() => new Map(categoryList.map((c) => [c.id, c])), [categoryList]);
  const items = review.data?.pages.flatMap((p) => p.items) ?? [];
  const cashAccounts = (accounts.data ?? []).filter(
    (a) => a.type === "asset" || a.type === "liability",
  );

  const onSubmit = (e: SyntheticEvent) => {
    e.preventDefault();
    setFilters({ ...draft });
  };

  return (
    <section>
      <header className="page-head">
        <h1>Transactions</h1>
      </header>
      <p className="lede">
        Suggestions come from your category rules (by priority) and built-in keywords; each shows
        its reason. Rules never change a category you set manually. Transfer status is shown
        separately from category.
      </p>
      <form className="inline-form toolbar" aria-label="Transaction filters" onSubmit={onSubmit}>
        <label>
          From{" "}
          <input
            type="date"
            value={draft.start_date ?? ""}
            onChange={(e) => {
              setDraft({ ...draft, start_date: e.target.value });
            }}
          />
        </label>
        <label>
          To{" "}
          <input
            type="date"
            value={draft.end_date ?? ""}
            onChange={(e) => {
              setDraft({ ...draft, end_date: e.target.value });
            }}
          />
        </label>
        <label>
          Account{" "}
          <select
            value={draft.account_id ?? ""}
            onChange={(e) => {
              setDraft({ ...draft, account_id: e.target.value });
            }}
          >
            <option value="">All accounts</option>
            {cashAccounts.map((a) => (
              <option key={a.id} value={a.id}>
                {a.label}
              </option>
            ))}
          </select>
        </label>
        <label>
          Category{" "}
          <select
            value={draft.category_id ?? ""}
            disabled={draft.uncategorized === true}
            onChange={(e) => {
              setDraft({ ...draft, category_id: e.target.value });
            }}
          >
            <option value="">All categories</option>
            {categoryList.map((c) => (
              <option key={c.id} value={c.id}>
                {c.path}
              </option>
            ))}
          </select>
        </label>
        <label>
          <input
            type="checkbox"
            checked={draft.uncategorized === true}
            onChange={(e) => {
              setDraft({
                ...draft,
                uncategorized: e.target.checked,
                category_id: e.target.checked ? "" : (draft.category_id ?? ""),
              });
            }}
          />{" "}
          Uncategorized only
        </label>
        <button type="submit" className="btn-primary">
          Apply filters
        </button>
        <button
          type="button"
          disabled={apply.isPending}
          onClick={() => {
            apply.mutate(filters);
          }}
        >
          Accept all suggestions
        </button>
      </form>
      {apply.data && (
        <p role="status" className="success">
          Accepted {apply.data.applied.length} suggestion(s); skipped {apply.data.skipped}.
        </p>
      )}
      {apply.isError && (
        <p role="alert" className="error">
          {errorText(apply.error)}
        </p>
      )}

      <QueryContent state={queryState(review)} loading={<p>Loading transactions…</p>}>
        {() =>
          items.length === 0 ? (
            <p>No transactions match these filters. Approve an import to see transactions here.</p>
          ) : (
            <div className="table-scroll">
              <table className="data-table review-table">
                <caption>Transactions for review</caption>
                <thead>
                  <tr>
                    <th scope="col">Date</th>
                    <th scope="col">Description and account</th>
                    <th scope="col" className="num">
                      Amount
                    </th>
                    <th scope="col">Category</th>
                    <th scope="col">Suggestion and reason</th>
                    <th scope="col">Actions</th>
                  </tr>
                </thead>
                <tbody>
                  {items.map((item) => (
                    <ReviewRow
                      key={item.event_id}
                      item={item}
                      categories={categoryList}
                      onLineage={setLineageId}
                    />
                  ))}
                </tbody>
              </table>
            </div>
          )
        }
      </QueryContent>
      {review.hasNextPage && (
        <button
          type="button"
          disabled={review.isFetchingNextPage}
          onClick={() => {
            void review.fetchNextPage();
          }}
        >
          Load more
        </button>
      )}
      {lineageId && (
        <LineageDrawer
          eventId={lineageId}
          categories={byId}
          onClose={() => {
            setLineageId(null);
          }}
        />
      )}
    </section>
  );
}
