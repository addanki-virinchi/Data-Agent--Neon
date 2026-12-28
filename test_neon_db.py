from pathlib import Path

import pytest

from neon_db import connect_neon


def test_neon_adapter_passes_only_validated_connection_options(monkeypatch):
    requests = []
    monkeypatch.setattr("neon_db.psycopg.connect", lambda **options: requests.append(options))
    url = "postgresql://test:dummy@ep-name.us-east-1.aws.neon.tech/neondb?sslmode=disable"
    connect_neon(url)
    assert requests[0]["host"] == "ep-name.us-east-1.aws.neon.tech"
    assert requests[0]["sslmode"] == "verify-full"
    assert Path(requests[0]["sslrootcert"]).is_file()
    assert requests[0]["channel_binding"] == "require"
    with pytest.raises(ValueError, match="Neon endpoint"):
        connect_neon("postgresql://test:dummy@localhost/neondb")
    assert len(requests) == 1
