import sqlite3
import zlib
from hashlib import sha1
from pathlib import Path

import nacl.exceptions
import nacl.secret
import pytest

from hpc_campaign.key import Key, read_key
from hpc_campaign.manager import Manager
from tests.integration.create_campaigns import (
    CAMPAIGN_NAMES,
    DATA_PATHS,
    DATASET_PATHS,
    IMAGE_PATHS,
    TEXT_PATHS,
    create_campaigns,
)


def test_create_remote_access_campaign_matrix(tmp_path: Path):
    source = Path(__file__).resolve().parents[1] / "testdata"
    data_root = tmp_path / "data"
    campaign_store = tmp_path / "campaigns"

    campaigns = create_campaigns(source, data_root, campaign_store)

    assert [campaign.name for campaign in campaigns] == list(CAMPAIGN_NAMES)
    assert (data_root / "archive/campaign-data.tar").is_file()
    assert (data_root / "archive/campaign-data.tar.idx").is_file()

    for campaign in campaigns:
        with sqlite3.connect(campaign) as connection:
            datasets = connection.execute("select name, fileformat from dataset where deltime = 0").fetchall()
            replicas = connection.execute("select count(*) from replica where deltime = 0").fetchone()
        assert {name for name, _file_format in datasets} == set(DATASET_PATHS)
        assert {file_format for _name, file_format in datasets} == {"ADIOS", "HDF5", "IMAGE", "TEXT"}
        assert replicas is not None and replicas[0] == len(DATASET_PATHS)


def test_create_encrypted_campaign_with_passwordless_key(tmp_path: Path, monkeypatch):
    repo_root = Path(__file__).resolve().parents[1]
    monkeypatch.chdir(repo_root)
    monkeypatch.setattr("hpc_campaign.key.getpass", lambda *_args: pytest.fail("Password must not be requested"))

    key_path = tmp_path / "campaign.key"
    key = Key()
    key.generate("Passwordless integration test key")
    key.write(str(key_path))

    loaded_key = read_key(str(key_path))
    assert loaded_key.salt == b""
    assert loaded_key.id == key.id
    assert loaded_key.get_decrypted_key() == key.key

    campaign = tmp_path / "testdata-encrypted.aca"
    manager = Manager(
        archive=campaign.name,
        hostname="encrypted-test",
        campaign_store=str(tmp_path),
        keyfile=str(key_path),
    )
    manager.open(create=True)
    try:
        for path in DATA_PATHS:
            manager.data(path)
        for path in IMAGE_PATHS:
            manager.image(path, store=True)
        for path in TEXT_PATHS:
            manager.text(path, store=True)
    finally:
        manager.close()

    # The catalog stays readable; embedded metadata and file contents are encrypted.
    with sqlite3.connect(campaign) as connection:
        datasets = connection.execute("select name, fileformat from dataset where deltime = 0").fetchall()
        replica_keys = connection.execute(
            "select k.keyid from replica r left join key k on k.rowid = r.keyid where r.deltime = 0"
        ).fetchall()
        payloads = connection.execute(
            "select d.name, f.compression, f.lenorig, f.checksum, f.data "
            "from dataset d join replica r on r.datasetid = d.rowid "
            "join repfiles rf on rf.replicaid = r.rowid join file f on f.fileid = rf.fileid "
            "where d.deltime = 0 and r.deltime = 0"
        ).fetchall()

    assert {name for name, _format in datasets} == set(DATASET_PATHS)
    assert {file_format for _name, file_format in datasets} == {"ADIOS", "HDF5", "IMAGE", "TEXT"}
    assert replica_keys == [(key.id,)] * len(DATASET_PATHS)
    assert {name for name, *_rest in payloads} == set(DATASET_PATHS)

    box = nacl.secret.SecretBox(loaded_key.get_decrypted_key())
    unrelated_key = Key()
    unrelated_key.generate("Unrelated key")
    wrong_box = nacl.secret.SecretBox(unrelated_key.get_decrypted_key())
    for dataset, compression, original_size, checksum, ciphertext in payloads:
        with pytest.raises(nacl.exceptions.CryptoError):
            wrong_box.decrypt(ciphertext)
        plaintext = box.decrypt(ciphertext)
        assert ciphertext != plaintext
        if compression:
            plaintext = zlib.decompress(plaintext)
        assert len(plaintext) == original_size
        assert sha1(plaintext).hexdigest() == checksum
        if dataset in TEXT_PATHS or dataset in IMAGE_PATHS:
            assert plaintext == (repo_root / dataset).read_bytes()
