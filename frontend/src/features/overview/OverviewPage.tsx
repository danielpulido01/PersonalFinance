import { useHealth } from "../../api/health";
import { PlaceholderPage } from "../../components/PlaceholderPage";

// TODO(WI-12): net worth, cash flow, data-quality alerts and USD/CRC switch.
export function OverviewPage() {
  const health = useHealth();
  let status: string;
  if (health.isPending) status = "Checking API...";
  else if (health.isError) status = "API unavailable";
  else status = `API ${health.data.status} (v${health.data.version})`;
  return (
    <PlaceholderPage title="Overview">
      <p role="status">{status}</p>
    </PlaceholderPage>
  );
}
