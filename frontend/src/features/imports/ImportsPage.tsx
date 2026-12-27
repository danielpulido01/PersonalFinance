import { useState } from "react";
import { useSearchParams } from "react-router";
import { ImportHistory } from "./ImportHistory";
import { ImportReview } from "./ImportReview";
import { NewImportForm } from "./NewImportForm";

/**
 * Imports: staged wizard (account + profile -> upload -> job status -> preview/decisions ->
 * explicit approval) and the import history. The open import lives in `?import=<id>`.
 */
export function ImportsPage() {
  const [params, setParams] = useSearchParams();
  const importId = params.get("import");
  const [reimportOf, setReimportOf] = useState<string | null>(null);

  function open(id: string, reimport = false) {
    setReimportOf(reimport ? id : null);
    setParams({ import: id });
  }

  return (
    <div className="imports-page">
      <header className="page-head">
        <h1>Imports</h1>
        {importId && (
          <button
            type="button"
            className="page-action"
            onClick={() => {
              setParams({});
            }}
          >
            Start a new import
          </button>
        )}
      </header>
      {importId ? (
        <>
          <ImportReview importId={importId} reimport={reimportOf === importId} />
        </>
      ) : (
        <NewImportForm
          onUploaded={(created) => {
            open(created.id, created.reimport);
          }}
        />
      )}
      <ImportHistory
        onOpen={(id) => {
          open(id);
        }}
      />
    </div>
  );
}
