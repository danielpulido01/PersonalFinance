function Message({ hint }: { hint: string }) {
  return (
    <>
      <div role="alert">
        <h1>Something went wrong</h1>
        <p className="lede">This page stopped because of an error. {hint}</p>
      </div>
      <button
        type="button"
        className="btn-primary"
        onClick={() => {
          // Not a new render: a page whose download failed stays failed until the next load.
          window.location.reload();
        }}
      >
        Reload page
      </button>
    </>
  );
}

/** In place of a page that failed to render or to download; the navigation around it stays. */
export function PageError() {
  return (
    <section className="page-narrow">
      <Message hint="The other pages still work. Reload to try this one again." />
    </section>
  );
}

/** When the error is outside the pages: in the navigation, the login or the setup. */
export function AppError() {
  return (
    <main className="app-error page-narrow">
      <Message hint="Reload to try again." />
    </main>
  );
}
