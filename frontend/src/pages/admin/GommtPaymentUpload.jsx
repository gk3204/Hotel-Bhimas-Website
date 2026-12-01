// v8z.9 (owner, 1 Dec): the Go-MMT payments file page. The accountant reaches it only while the admin
// allows it (Settings -> Accountant access); the server refuses the upload otherwise.
import React from "react";
import { PageShell, Card } from "../../components/admin/BackofficeUI";
import GommtPaymentFileUpload from "../../components/admin/GommtPaymentFileUpload";

export default function GommtPaymentUpload() {
  return (
    <PageShell icon="📥" title="Go-MMT Payment File"
      subtitle="When Go-MMT's payment mail does not come: upload the payments file from the Go-MMT extranet.">
      <Card>
        <div className="p-5"><GommtPaymentFileUpload /></div>
      </Card>
    </PageShell>
  );
}
