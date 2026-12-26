"""The storage account that an Azure connection string names."""


def storage_endpoint(connection_string: str) -> str | None:
    """Host and path of the blob endpoint, without scheme, login or query.

    None when the string names no account; the client then refuses it.
    """
    pairs = (part.partition("=") for part in connection_string.split(";"))
    settings = {key.strip().upper(): value.strip() for key, _separator, value in pairs}
    # The client asks for this one first and reads nothing else then.
    if "USEDEVELOPMENTSTORAGE" in settings and settings["USEDEVELOPMENTSTORAGE"] == "true":
        return "127.0.0.1:10000/devstoreaccount1"
    if "BLOBENDPOINT" in settings:
        address = settings["BLOBENDPOINT"].split("://", 1)[-1].partition("?")[0].partition("#")[0]
        host, slash, path = address.partition("/")
        return f"{host.rpartition('@')[2]}{slash}{path}".rstrip("/").lower()
    if "ACCOUNTNAME" not in settings:
        return None
    suffix = settings["ENDPOINTSUFFIX"] if "ENDPOINTSUFFIX" in settings else "core.windows.net"
    return f"{settings['ACCOUNTNAME']}.blob.{suffix}".lower()
