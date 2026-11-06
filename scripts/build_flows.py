"""Write the Power Automate flow definitions (Logic Apps workflow-definition JSON, the format inside a solution's
Workflows/*.json 'definition' block).

    python scripts/build_flows.py      # -> power-platform/power-automate/*.json

Hand-written against the connector operation IDs; not imported into a tenant (see power-platform/README.md).
"""
import json
from pathlib import Path

OUT = Path(__file__).resolve().parents[1] / "power-platform" / "power-automate"
SCHEMA = "https://schema.management.azure.com/providers/Microsoft.Logic/schemas/2016-06-01/workflowdefinition.json#"
AUTH = "@parameters('$authentication')"


def P(n):
    return f"@parameters('{n} ({n})')"


def Pi(n):  # inside a string
    return f"@{{parameters('{n} ({n})')}}"


def params(**names):
    return {"$connections": {"defaultValue": {}, "type": "Object"},
            "$authentication": {"defaultValue": {}, "type": "SecureObject"},
            **{f"{k} ({k})": {"type": "String", "defaultValue": v} for k, v in names.items()}}


def api(name, op):
    return {"connectionName": f"shared_{name}", "operationId": op, "apiId": f"/providers/Microsoft.PowerApps/apis/shared_{name}"}


def sp(op, table, after=None, **p):
    return {"type": "OpenApiConnection", "runAfter": after or {}, "inputs": {
        "host": api("sharepointonline", op), "parameters": {"dataset": P("qra_SiteUrl"), "table": table, **p},
        "authentication": AUTH}}


def audit(after, actor, action, doc, payload):
    """Audit entry via the API so the hash chain is computed in one place."""
    return {"type": "Http", "runAfter": after, "inputs": {
        "method": "POST", "uri": f"{Pi('qra_ApiBaseUrl')}/audit",
        "headers": {"Content-Type": "application/json", "x-api-key": P("qra_ApiKey")},
        "body": {"actor": actor, "action": action, "doc_id": doc, "payload": payload}},
        "runtimeConfiguration": {"secureData": {"properties": ["inputs"]}},
        "description": "Appends to the hash-chained audit log (API writes the SharePoint 'Inspection Audit Log' item)."}


COMMON = dict(  # noqa: C408
    qra_SiteUrl="https://contoso.sharepoint.com/sites/quality", qra_ApiBaseUrl="https://qra-api.azurewebsites.net",
              qra_ApiKey="", qra_PromptId="<AI Builder prompt id: Inspection summary>",
              qra_StewardsTeamId="", qra_StewardsChannelId="", qra_QualityEngineers="quality-engineers@contoso.com",
              qra_QmHead="qm-head@contoso.com", qra_Management="quality-management@contoso.com")

# ------------------------------------------------------------------------------------------------ 1. intake ------
doc = "@{triggerOutputs()?['body/{FilenameWithExtension}']}"
intake = {"$schema": SCHEMA, "contentVersion": "1.0.0.0", "parameters": params(**COMMON),
  "triggers": {"When_a_report_lands_in_the_inbox": {"type": "OpenApiConnection", "recurrence": {"frequency": "Minute", "interval": 3},
     "splitOn": "@triggerOutputs()?['body/value']",
     "inputs": {"host": api("sharepointonline", "GetOnNewFileItems"),
                "parameters": {"dataset": P("qra_SiteUrl"), "table": "Inspection Reports Inbox"}, "authentication": AUTH}}},
  "actions": {
    "Try": {"type": "Scope", "runAfter": {}, "actions": {
      "Get_file_content": {"type": "OpenApiConnection", "runAfter": {}, "inputs": {
          "host": api("sharepointonline", "GetFileContent"),
          "parameters": {"dataset": P("qra_SiteUrl"), "id": "@triggerOutputs()?['body/{Identifier}']", "inferContentType": True},
          "authentication": AUTH}},
      "Recent_report_numbers": sp("GetItems", "Inspection Documents", {"Get_file_content": ["Succeeded"]},
          **{"$filter": "Received ge '@{addDays(utcNow(), -180)}'", "$select": "ReportNo", "$top": 5000}),
      "Report_numbers_csv": {"type": "Select", "runAfter": {"Recent_report_numbers": ["Succeeded"]},
          "inputs": {"from": "@outputs('Recent_report_numbers')?['body/value']", "select": "@item()?['ReportNo']"}},
      "Extract_and_validate": {"type": "Http", "runAfter": {"Report_numbers_csv": ["Succeeded"]}, "inputs": {
          "method": "POST", "uri": f"{Pi('qra_ApiBaseUrl')}/process", "headers": {"x-api-key": P("qra_ApiKey")},
          "body": {"$content-type": "multipart/form-data", "$multipart": [
              {"headers": {"Content-Disposition": f"form-data; name=\"file\"; filename=\"{doc}\""}, "body": "@body('Get_file_content')"},
              {"headers": {"Content-Disposition": "form-data; name=\"received\""}, "body": "@{formatDateTime(triggerOutputs()?['body/Created'], 'yyyy-MM-dd')}"},
              {"headers": {"Content-Disposition": "form-data; name=\"seen_report_nos\""}, "body": "@{join(body('Report_numbers_csv'), ',')}"}]}},
          "runtimeConfiguration": {"secureData": {"properties": ["inputs"]}},
          "retryPolicy": {"type": "exponential", "count": 3, "interval": "PT30S"}, "limit": {"timeout": "PT5M"}},
      "Result": {"type": "ParseJson", "runAfter": {"Extract_and_validate": ["Succeeded"]},
          "inputs": {"content": "@body('Extract_and_validate')", "schema": {"type": "object", "properties": {
              "record": {"type": "object"}, "validation": {"type": "object", "properties": {"queue": {"type": "string"},
              "exceptions": {"type": "array"}, "canonical": {"type": "object"}, "characteristics": {"type": "array"}}},
              "summary": {"type": "object"}}}}},
      "Copilot_summary": {"type": "OpenApiConnection", "runAfter": {"Result": ["Succeeded"]}, "inputs": {
          "host": api("commondataserviceforapps", "aibuilderpredict_customprompt"),
          "parameters": {"recordId": P("qra_PromptId"),
                         "item/requestv2/record": "@{string(body('Result')?['validation'])}",
                         "item/requestv2/supplier_remarks": "@{body('Result')?['record']?['fields']?['remarks']?['raw']}"},
          "authentication": AUTH},
          "description": "AI Builder 'Run a prompt' with power-platform/copilot/inspection-summary.prompt.md"},
      "Grounding_check": {"type": "Http", "runAfter": {"Copilot_summary": ["Succeeded"]}, "inputs": {
          "method": "POST", "uri": f"{Pi('qra_ApiBaseUrl')}/grounding-check",
          "headers": {"Content-Type": "application/json", "x-api-key": P("qra_ApiKey")},
          "body": {"summary": "@{outputs('Copilot_summary')?['body/responsev2/predictionOutput/text']}",
                   "canonical": "@body('Result')?['validation']?['canonical']",
                   "characteristics": "@body('Result')?['validation']?['characteristics']"}},
          "runtimeConfiguration": {"secureData": {"properties": ["inputs"]}}},
      "Summary_to_use": {"type": "Compose", "runAfter": {"Grounding_check": ["Succeeded", "Failed"]},
          "inputs": "@if(equals(body('Grounding_check')?['ok'], true), outputs('Copilot_summary')?['body/responsev2/predictionOutput/text'], body('Result')?['summary']?['text'])",
          "description": "Copilot text only if every number/ID/name checks out; otherwise the template summary from the API"},
      "Status": {"type": "Compose", "runAfter": {"Summary_to_use": ["Succeeded"]},
          "inputs": "@if(equals(body('Result')?['validation']?['queue'], 'auto_approved'), 'booked', body('Result')?['validation']?['queue'])"},
      "Create_document_item": sp("PostItem", "Inspection Documents", {"Status": ["Succeeded"]}, **{
          "item/Title": doc, "item/DocId": "@{triggerOutputs()?['body/ID']}",
          "item/Received": "@triggerOutputs()?['body/Created']", "item/Status/Value": "@outputs('Status')",
          "item/SupplierNo": "@body('Result')?['validation']?['canonical']?['supplier_no']",
          "item/SupplierName": "@body('Result')?['validation']?['canonical']?['supplier_name']",
          "item/PartNo": "@body('Result')?['validation']?['canonical']?['part_no']",
          "item/ReportNo": "@body('Result')?['validation']?['canonical']?['report_no']",
          "item/LotNo": "@body('Result')?['validation']?['canonical']?['lot_no']",
          "item/LotSize": "@body('Result')?['validation']?['canonical']?['lot_size']",
          "item/SampleSize": "@body('Result')?['validation']?['canonical']?['sample_size']",
          "item/NokCount": "@body('Result')?['validation']?['canonical']?['n_nok']",
          "item/PageConfidence": "@body('Result')?['record']?['page_conf']",
          "item/OpenExceptions": "@{join(xpath(xml(json(concat('{\"r\":{\"e\":', string(body('Result')?['validation']?['exceptions']), '}}'))), '//e/message/text()'), decodeUriComponent('%0A'))}",
          "item/Summary": "@{outputs('Summary_to_use')}",
          "item/SummarySource/Value": "@{if(equals(body('Grounding_check')?['ok'], true), 'copilot', 'template')}",
          "item/RecordJson": "@{string(body('Result')?['record'])}", "item/ValidationJson": "@{string(body('Result')?['validation'])}",
          "item/BookedAt": "@{if(equals(outputs('Status'), 'booked'), utcNow(), null)}"}),
      "Audit_processed": audit({"Create_document_item": ["Succeeded"]}, "flow:intake", "validated",
                               "@{triggerOutputs()?['body/ID']}", {"status": "@{outputs('Status')}",
                                "exceptions": "@body('Result')?['validation']?['exceptions']"}),
      "Route": {"type": "Switch", "runAfter": {"Create_document_item": ["Succeeded"]}, "expression": "@outputs('Status')",
        "cases": {
          "Data_check": {"case": "data_review", "actions": {"Tell_the_data_stewards": {"type": "OpenApiConnection", "inputs": {
              "host": api("teams", "PostMessageToConversation"), "parameters": {"poster": "Flow bot", "location": "Channel",
              "body/recipient/groupId": P("qra_StewardsTeamId"), "body/recipient/channelId": P("qra_StewardsChannelId"),
              "body/messageBody": f"<p>{doc} needs a data check: @{{body('Result')?['validation']?['next_step']}}</p><p>@{{outputs('Summary_to_use')}}</p>"},
              "authentication": AUTH}}}},
          "Quality": {"case": "quality_decision", "actions": {"Start_quality_approval": {"type": "Workflow", "inputs": {
              "host": {"workflowReferenceName": "<id of 'Inspection - quality decision' child flow>"},
              "body": {"text": "@{outputs('Create_document_item')?['body/ID']}"}}}}},
          "Supplier": {"case": "supplier_request", "actions": {"Ask_supplier_for_a_readable_copy": {"type": "OpenApiConnection", "inputs": {
              "host": api("office365", "SendEmailV2"), "parameters": {
                "emailMessage/To": "@{triggerOutputs()?['body/SupplierContact']}",
                "emailMessage/Subject": "Inspection report not readable: please resend as PDF",
                "emailMessage/Body": f"<p>We could not read the inspection report {doc} reliably (scan quality). Please send it again as a PDF generated from your system, not a scan. Thank you.</p>"},
              "authentication": AUTH}}}}},
        "default": {"actions": {}}}}},
    "Catch": {"type": "Scope", "runAfter": {"Try": ["Failed", "TimedOut"]}, "actions": {
      "Filter_failed_actions": {"type": "Query", "runAfter": {}, "inputs": {"from": "@result('Try')",
                                "where": "@equals(item()['status'], 'Failed')"}},
      "Park_in_dead_letter": sp("PostItem", "Inspection Dead Letter", {"Filter_failed_actions": ["Succeeded"]}, **{
          "item/Title": doc, "item/DocId": "@{triggerOutputs()?['body/ID']}",
          "item/FileLink": "@{triggerOutputs()?['body/{Link}']}",
          "item/Error": "@{string(body('Filter_failed_actions'))}",
          "item/FlowRunUrl": "@{concat('https://make.powerautomate.com/environments/', workflow()?['tags']?['environmentName'], '/flows/', workflow()?['name'], '/runs/', workflow()?['run']?['name'])}"}),
      "Alert_the_team": {"type": "OpenApiConnection", "runAfter": {"Park_in_dead_letter": ["Succeeded"]}, "inputs": {
          "host": api("teams", "PostMessageToConversation"), "parameters": {"poster": "Flow bot", "location": "Channel",
          "body/recipient/groupId": P("qra_StewardsTeamId"), "body/recipient/channelId": P("qra_StewardsChannelId"),
          "body/messageBody": f"<p><b>Processing failed</b> for {doc} after retries. It's in the dead-letter list; nothing was booked.</p>"},
          "authentication": AUTH}}},
      "description": "Runs only if anything in Try failed or timed out: the document is never lost, never half-booked."}},
  "outputs": {}}
# ------------------------------------------------------------------------------------------------ 2. approval ----
approval = {"$schema": SCHEMA, "contentVersion": "1.0.0.0", "parameters": params(**COMMON),
  "triggers": {"manual": {"type": "Request", "kind": "Button", "inputs": {"schema": {"type": "object",
      "properties": {"text": {"title": "ItemId", "type": "string", "x-ms-content-hint": "TEXT"}}, "required": ["text"]}}}},
  "actions": {
    "Get_document": sp("GetItem", "Inspection Documents", None, id="@triggerBody()['text']"),
    "Document": {"type": "Compose", "runAfter": {"Get_document": ["Succeeded"]}, "inputs": "@body('Get_document')"},
    "Correctors": {"type": "Http", "runAfter": {"Document": ["Succeeded"]}, "inputs": {
        "method": "GET", "uri": f"{Pi('qra_ApiBaseUrl')}/audit/correctors?doc_id=@{{outputs('Document')?['DocId']}}",
        "headers": {"x-api-key": P("qra_ApiKey")}},
        "description": "who corrected this document's data: they may not decide on it (four-eyes)"},
    "Quality_decision": {"type": "OpenApiConnectionWebhook", "runAfter": {"Correctors": ["Succeeded"]}, "inputs": {
        "host": api("approvals", "StartAndWaitForAnApproval"),
        "parameters": {"approvalType": "CustomResponse",
                       "WebhookApprovalCreationInput/title": "Lot decision: @{outputs('Document')?['PartNo']} from @{outputs('Document')?['SupplierName']}",
                       "WebhookApprovalCreationInput/responseOptions": ["Accept", "Reject", "Conditional release"],
                       "WebhookApprovalCreationInput/assignedTo": P("qra_QualityEngineers"),
                       "WebhookApprovalCreationInput/details": "@{outputs('Document')?['Summary']}\n\n**Open points:**\n@{outputs('Document')?['OpenExceptions']}",
                       "WebhookApprovalCreationInput/itemLink": "@{outputs('Document')?['{Link}']}",
                       "WebhookApprovalCreationInput/enableNotifications": True, "WebhookApprovalCreationInput/enableReassignment": True},
        "authentication": AUTH}},
    "Engineer": {"type": "Compose", "runAfter": {"Quality_decision": ["Succeeded"]},
                 "inputs": "@first(body('Quality_decision')?['responses'])"},
    "Four_eyes_ok": {"type": "If", "runAfter": {"Engineer": ["Succeeded"]},
      "expression": {"not": {"contains": ["@body('Correctors')", "@outputs('Engineer')?['responder/email']"]}},
      "actions": {
        "Which_decision": {"type": "Switch", "runAfter": {}, "expression": "@body('Quality_decision')?['outcome']", "cases": {
          "Conditional": {"case": "Conditional release", "actions": {
            "QM_head_approval": {"type": "OpenApiConnectionWebhook", "runAfter": {}, "inputs": {
                "host": api("approvals", "StartAndWaitForAnApproval"),
                "parameters": {"approvalType": "Basic",
                               "WebhookApprovalCreationInput/title": "Conditional release: @{outputs('Document')?['PartNo']} lot @{outputs('Document')?['LotNo']}",
                               "WebhookApprovalCreationInput/assignedTo": P("qra_QmHead"),
                               "WebhookApprovalCreationInput/details": "Proposed by @{outputs('Engineer')?['responder/displayName']}: @{outputs('Engineer')?['comments']}\n\n@{outputs('Document')?['Summary']}"},
                "authentication": AUTH}},
            "QM_approved_by_someone_else": {"type": "If", "runAfter": {"QM_head_approval": ["Succeeded"]},
              "expression": {"and": [{"equals": ["@body('QM_head_approval')?['outcome']", "Approve"]},
                                     {"not": {"equals": ["@first(body('QM_head_approval')?['responses'])?['responder/email']",
                                                         "@outputs('Engineer')?['responder/email']"]}}]},
              "actions": {"Book_conditional": sp("PatchItem", "Inspection Documents", None, **{
                  "id": "@outputs('Document')?['ID']", "item/Status/Value": "booked", "item/Decision/Value": "conditional",
                  "item/DecidedBy/Claims": "@outputs('Engineer')?['responder/email']",
                  "item/QmApprovedBy/Claims": "@first(body('QM_head_approval')?['responses'])?['responder/email']",
                  "item/BookedAt": "@utcNow()"})},
              "else": {"actions": {"Back_to_quality_decision": sp("PatchItem", "Inspection Documents", None, **{
                  "id": "@outputs('Document')?['ID']", "item/Status/Value": "quality_decision"})}}}}},
          "Reject": {"case": "Reject", "actions": {
            "Book_rejected": sp("PatchItem", "Inspection Documents", None, **{
                "id": "@outputs('Document')?['ID']", "item/Status/Value": "booked", "item/Decision/Value": "reject",
                "item/DecidedBy/Claims": "@outputs('Engineer')?['responder/email']", "item/BookedAt": "@utcNow()"}),
            "Request_8D_from_supplier": {"type": "OpenApiConnection", "runAfter": {"Book_rejected": ["Succeeded"]}, "inputs": {
                "host": api("office365", "SendEmailV2"), "parameters": {
                  "emailMessage/To": "@{outputs('Document')?['SupplierContact']}",
                  "emailMessage/Subject": "Lot rejected: @{outputs('Document')?['PartNo']} lot @{outputs('Document')?['LotNo']} - 8D report requested",
                  "emailMessage/Body": "<p>@{outputs('Document')?['Summary']}</p><p>Please send an 8D report within 10 working days.</p>"},
                "authentication": AUTH}}}},
          "Accept": {"case": "Accept", "actions": {"Book_accepted": sp("PatchItem", "Inspection Documents", None, **{
              "id": "@outputs('Document')?['ID']", "item/Status/Value": "booked", "item/Decision/Value": "accept",
              "item/DecidedBy/Claims": "@outputs('Engineer')?['responder/email']", "item/BookedAt": "@utcNow()"})}}},
          "default": {"actions": {}}},
        "Audit_decision": audit({"Which_decision": ["Succeeded"]}, "@{outputs('Engineer')?['responder/email']}",
                                "quality_decision", "@{outputs('Document')?['DocId']}",
                                {"outcome": "@{body('Quality_decision')?['outcome']}", "comment": "@{outputs('Engineer')?['comments']}"})},
      "else": {"actions": {"Restart_with_someone_else": {"type": "Workflow", "inputs": {
          "host": {"workflowReferenceName": "<this flow's id>"}, "body": {"text": "@triggerBody()['text']"}},
          "description": "the responder had corrected the data themselves; the approval is started again (Approvals lets a colleague take it)"}}}}},
  "outputs": {}}

# ------------------------------------------------------------------------------------------------ 3. weekly -------
weekly = {"$schema": SCHEMA, "contentVersion": "1.0.0.0", "parameters": params(**COMMON),
  "triggers": {"Friday_4pm": {"type": "Recurrence", "recurrence": {"frequency": "Week", "interval": 1,
      "timeZone": "W. Europe Standard Time", "schedule": {"weekDays": ["Friday"], "hours": ["16"], "minutes": [0]}}}},
  "actions": {
    "Report_html": {"type": "Http", "runAfter": {}, "inputs": {"method": "GET",
        "uri": f"{Pi('qra_ApiBaseUrl')}/reports/weekly?week_ending=@{{formatDateTime(convertFromUtc(utcNow(), 'W. Europe Standard Time'), 'yyyy-MM-dd')}}",
        "headers": {"x-api-key": P("qra_ApiKey")}}, "runtimeConfiguration": {"secureData": {"properties": ["inputs"]}}},
    "Save_html_to_OneDrive": {"type": "OpenApiConnection", "runAfter": {"Report_html": ["Succeeded"]}, "inputs": {
        "host": api("onedriveforbusiness", "CreateFile"), "parameters": {"folderPath": "/QualityReports",
        "name": "incoming-quality-@{formatDateTime(utcNow(), 'yyyy-MM-dd')}.html", "body": "@body('Report_html')"},
        "authentication": AUTH}},
    "Convert_to_PDF": {"type": "OpenApiConnection", "runAfter": {"Save_html_to_OneDrive": ["Succeeded"]}, "inputs": {
        "host": api("onedriveforbusiness", "ConvertFile"), "parameters": {"id": "@body('Save_html_to_OneDrive')?['Id']", "type": "PDF"},
        "authentication": AUTH}},
    "Archive_in_SharePoint": {"type": "OpenApiConnection", "runAfter": {"Convert_to_PDF": ["Succeeded"]}, "inputs": {
        "host": api("sharepointonline", "CreateFile"), "parameters": {"dataset": P("qra_SiteUrl"), "folderPath": "/QualityReports",
        "name": "incoming-quality-@{formatDateTime(utcNow(), 'yyyy-MM-dd')}.pdf", "body": "@body('Convert_to_PDF')"},
        "authentication": AUTH}},
    "Mail_management": {"type": "OpenApiConnection", "runAfter": {"Archive_in_SharePoint": ["Succeeded"]}, "inputs": {
        "host": api("office365", "SendEmailV2"), "parameters": {"emailMessage/To": P("qra_Management"),
        "emailMessage/Subject": "Incoming quality: week @{formatDateTime(utcNow(), 'yyyy-MM-dd')}",
        "emailMessage/Body": "@body('Report_html')",
        "emailMessage/Attachments": [{"Name": "incoming-quality-@{formatDateTime(utcNow(), 'yyyy-MM-dd')}.pdf",
                                      "ContentBytes": "@{base64(body('Convert_to_PDF'))}"}]},
        "authentication": AUTH}}},
  "outputs": {}}

# ------------------------------------------------------------------------------------------------ 4. SLA ----------
sla = {"$schema": SCHEMA, "contentVersion": "1.0.0.0", "parameters": params(**COMMON),
  "triggers": {"Every_hour_on_workdays": {"type": "Recurrence", "recurrence": {"frequency": "Hour", "interval": 1,
      "timeZone": "W. Europe Standard Time", "schedule": {"weekDays": ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday"]}}}},
  "actions": {
    "Open_documents": sp("GetItems", "Inspection Documents", None, **{
        "$filter": "Status eq 'data_review' or Status eq 'quality_decision' or Status eq 'qm_approval' or Status eq 'supplier_request'",
        "$top": 1000}),
    "Overdue": {"type": "Query", "runAfter": {"Open_documents": ["Succeeded"]}, "inputs": {
        "from": "@outputs('Open_documents')?['body/value']",
        "where": "@greater(div(sub(ticks(utcNow()), ticks(item()?['Received'])), 36000000000), if(equals(item()?['Status/Value'], 'data_review'), 8, if(equals(item()?['Status/Value'], 'supplier_request'), 72, 24)))"},
        "description": "SLA hours per queue as in config/quality_policy.yaml: data 8, quality 24, supplier 72"},
    "Any_overdue": {"type": "If", "runAfter": {"Overdue": ["Succeeded"]},
      "expression": {"greater": ["@length(body('Overdue'))", 0]},
      "actions": {"Escalate": {"type": "OpenApiConnection", "inputs": {"host": api("teams", "PostMessageToConversation"),
          "parameters": {"poster": "Flow bot", "location": "Channel", "body/recipient/groupId": P("qra_StewardsTeamId"),
                         "body/recipient/channelId": P("qra_StewardsChannelId"),
                         "body/messageBody": "<p><b>@{length(body('Overdue'))} inspection documents are past their SLA.</b> Oldest first in the review app.</p>"},
          "authentication": AUTH}}}, "else": {"actions": {}}}},
  "outputs": {}}

# ------------------------------------------------------------------------------------------------ 5/6. app helpers -
pa_trigger = lambda props: {"manual": {"type": "Request", "kind": "PowerAppV2", "inputs": {"schema": {  # noqa: E731
    "type": "object", "properties": props, "required": list(props)}}}}
revalidate = {"$schema": SCHEMA, "contentVersion": "1.0.0.0", "parameters": params(**COMMON),
  "triggers": pa_trigger({"number": {"title": "ItemId", "type": "number", "x-ms-content-hint": "NUMBER"},
                          "text": {"title": "Corrections", "type": "string", "x-ms-content-hint": "TEXT"},
                          "text_1": {"title": "Reason", "type": "string", "x-ms-content-hint": "TEXT"}}),
  "actions": {
    "Get_document": sp("GetItem", "Inspection Documents", None, id="@triggerBody()['number']"),
    "Apply_and_validate": {"type": "Http", "runAfter": {"Get_document": ["Succeeded"]}, "inputs": {
        "method": "POST", "uri": f"{Pi('qra_ApiBaseUrl')}/review/apply",
        "headers": {"Content-Type": "application/json", "x-api-key": P("qra_ApiKey")},
        "body": {"record": "@json(body('Get_document')?['RecordJson'])", "corrections": "@json(triggerBody()['text'])",
                 "received": "@{formatDateTime(body('Get_document')?['Received'], 'yyyy-MM-dd')}",
                 "actor": "@{triggerOutputs()?['headers']?['x-ms-user-email']}", "reason": "@triggerBody()['text_1']",
                 "doc_id": "@{body('Get_document')?['DocId']}"}},
        "runtimeConfiguration": {"secureData": {"properties": ["inputs"]}},
        "description": "applies the changed fields, writes one audit event per change (old -> new, who, why), re-validates"},
    "Update_document": sp("PatchItem", "Inspection Documents", {"Apply_and_validate": ["Succeeded"]}, **{
        "id": "@triggerBody()['number']",
        "item/Status/Value": "@{body('Apply_and_validate')?['status']}",
        "item/RecordJson": "@{string(body('Apply_and_validate')?['record'])}",
        "item/ValidationJson": "@{string(body('Apply_and_validate')?['validation'])}",
        "item/OpenExceptions": "@{body('Apply_and_validate')?['open_text']}"}),
    "Back_to_the_app": {"type": "Response", "kind": "PowerApp", "runAfter": {"Update_document": ["Succeeded"]},
        "inputs": {"statusCode": 200, "body": {"status": "@{body('Apply_and_validate')?['status']}"},
                   "schema": {"type": "object", "properties": {"status": {"type": "string"}}}}}},
  "outputs": {}}
correctors = {"$schema": SCHEMA, "contentVersion": "1.0.0.0", "parameters": params(**COMMON),
  "triggers": pa_trigger({"text": {"title": "DocId", "type": "string", "x-ms-content-hint": "TEXT"}}),
  "actions": {
    "Who_corrected": {"type": "Http", "runAfter": {}, "inputs": {"method": "GET",
        "uri": f"{Pi('qra_ApiBaseUrl')}/audit/correctors?doc_id=@{{triggerBody()['text']}}", "headers": {"x-api-key": P("qra_ApiKey")}}},
    "Back_to_the_app": {"type": "Response", "kind": "PowerApp", "runAfter": {"Who_corrected": ["Succeeded"]},
        "inputs": {"statusCode": 200, "body": {"correctors": "@{join(body('Who_corrected'), ',')}"},
                   "schema": {"type": "object", "properties": {"correctors": {"type": "string"}}}}}},
  "outputs": {}}

for name, d in [("revalidate", revalidate), ("correctors", correctors), ("intake-and-process", intake), ("quality-decision.child", approval), ("weekly-report", weekly),
                ("sla-escalation", sla)]:
    (OUT / f"{name}.json").write_text(json.dumps(d, indent=2, ensure_ascii=False), encoding="utf-8")
    print(OUT / f"{name}.json")
