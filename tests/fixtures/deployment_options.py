"""Deployment-like options used by offline plugin admission tests."""

AZURE_SAFETY_OPTIONS = {"endpoint": "https://deployment-safety.cognitiveservices.azure.com"}
AZURE_UNDERSTANDING_OPTIONS = {"endpoint": "https://deployment-ai.services.ai.azure.com"}
AZURE_DOCUMENT_OPTIONS = {"endpoint": "https://deployment-document.cognitiveservices.azure.com"}
AZURE_SEARCH_OPTIONS = {"endpoint": "https://deployment-search.search.windows.net"}
AZURE_BLOB_OPTIONS = {"account_url": "https://deploymentblob.blob.core.windows.net"}
DATAVERSE_OPTIONS = {"environment_url": "https://deployment.crm.dynamics.com"}
POWER_AUTOMATE_OPTIONS = {
    "trigger_url": "https://deployment-flow.example.org/workflows/deployment/triggers/manual/paths/invoke",
    "allowed_origin": "https://deployment-flow.example.org",
}
AWS_S3_OPTIONS = {"bucket": "deployment-records"}
DATABASE_OPTIONS = {"table": "deployment_records"}

_BY_PLUGIN = {
    ("source", "azure_blob"): AZURE_BLOB_OPTIONS,
    ("sink", "azure_blob"): AZURE_BLOB_OPTIONS,
    ("source", "dataverse"): DATAVERSE_OPTIONS,
    ("sink", "dataverse"): DATAVERSE_OPTIONS,
    ("source", "power_automate"): POWER_AUTOMATE_OPTIONS,
    ("sink", "power_automate"): POWER_AUTOMATE_OPTIONS,
    ("source", "aws_s3"): AWS_S3_OPTIONS,
    ("sink", "aws_s3"): AWS_S3_OPTIONS,
    ("sink", "database"): DATABASE_OPTIONS,
    ("transform", "azure_ai_search"): AZURE_SEARCH_OPTIONS,
    ("transform", "azure_content_safety"): AZURE_SAFETY_OPTIONS,
    ("transform", "azure_content_understanding"): AZURE_UNDERSTANDING_OPTIONS,
    ("transform", "azure_document_intelligence"): AZURE_DOCUMENT_OPTIONS,
    ("transform", "azure_prompt_shield"): AZURE_SAFETY_OPTIONS,
}


def with_deployment_connection_options(kind: str, plugin: str, options: dict[str, object]) -> dict[str, object]:
    """Replace displayed connection examples before constructing a test plugin."""
    return {**options, **_BY_PLUGIN.get((kind, plugin), {})}
