import { Link } from "react-router";

export function NotFoundPage() {
  return (
    <section aria-labelledby="page-title" className="page-narrow">
      <h1 id="page-title">Not found</h1>
      <p className="lede">There is no page at this address.</p>
      <Link className="button btn-primary" to="/">
        Go to Overview
      </Link>
    </section>
  );
}
