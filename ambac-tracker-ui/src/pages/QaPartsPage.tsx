import {
    Tabs,
    TabsList,
    TabsTrigger,
} from "@/components/ui/tabs";
import { useState } from "react";
import {QaPartsInProcessPage} from "@/pages/editors/QaPartsInProcessPage.tsx"
import {QaWorkOrdersPage} from "@/pages/editors/QaWorkOrdersPage.tsx"
import {QaQuarantinePage} from "@/pages/editors/QaQuarantinePage.tsx";
import {AuditLogViewerPage} from "@/pages/editors/HistoryPage.tsx";

export default function QaPartsPage() {
    const [activeTab, setActiveTab] = useState("workorders");

    return (
        // Tabs carry the page gutter; each tab's list page brings its own p-6.
        <div className="container mx-auto space-y-4 pt-6">
            <Tabs value={activeTab} onValueChange={setActiveTab} className="px-6">
                <TabsList>
                    <TabsTrigger value="workorders">Work Orders</TabsTrigger>
                    {/*<TabsTrigger value="parts">Parts</TabsTrigger>*/}
                    <TabsTrigger value="quarantine">Quarantined</TabsTrigger>
                    <TabsTrigger value="history">History</TabsTrigger>
                </TabsList>
            </Tabs>

            {/* All tab contents are mounted and hidden via Tailwind */}
            <div className={activeTab === "workorders" ? "" : "hidden"}>
                <QaWorkOrdersPage />
            </div>
            
            <div className={activeTab === "parts" ? "" : "hidden"}>
                <QaPartsInProcessPage />
            </div>

            <div className={activeTab === "quarantine" ? "" : "hidden"}>
                <QaQuarantinePage />
            </div>

            <div className={activeTab === "history" ? "" : "hidden"}>
                <AuditLogViewerPage/>
            </div>
        </div>
    );
}
