"""Cache aliases for reviewed policy/logging-only changes.

Match complete file bytes: later numerical edits automatically invalidate caches.
Do not add aliases for changed inference algorithms or settings.
"""
from .storage import sha256

POLICY_ONLY = {
    "6d2702884592ca28a6fba2875b24dc2afd7ef149f8bfb24ac11acb95d9c60f0f": "8e5e7e5e2c6f677299d4a6081f20c5e7c2fb0fe17f18c0e0a4e5599bb01f8b1a",
    "61da72ab4b9ea248ee5c79eefee6282b91c7dc1773fcf72e9186d382893c4f04": "8e5e7e5e2c6f677299d4a6081f20c5e7c2fb0fe17f18c0e0a4e5599bb01f8b1a",
    "a0fa66d293dde00400c3367fc68cb6b9faeae591c87cabeeb8e06a0bf9f5feaa": "d0d32032fad3470cc4801134d4bf4fafdf8bfc5bc805228ece5cc8dabe4f370e",
    "0b479a3a33a4f4df3804ee57e233f314dd5554044c1af6a274317878241fc972": "6c1de70d9628ae41528a4494de39034764e0b938982d61c7470e631a371f4435",
    "f47c0da4b7f7671931174e2aaf8ed09a7d1fde1047fd3c07d96065b8cc14425b": "3125b5a360d71c229a958a553548af0f03c82b58698f1b758a14f2048a2f7e92",
    "7cf59b6f095e76bbaf372664659a0fe4810a499473e06db64056cf4865bdd4d6": "8e5e7e5e2c6f677299d4a6081f20c5e7c2fb0fe17f18c0e0a4e5599bb01f8b1a",
    "951f52af4e4820ab63cda224dbda7b6e3d464a3d893a81759d89b99226546e1e": "6c1de70d9628ae41528a4494de39034764e0b938982d61c7470e631a371f4435",
    "a2fb18686236d6852df13f03b95890860e961b63072d809eeaf5cd3331edd6bc": "3125b5a360d71c229a958a553548af0f03c82b58698f1b758a14f2048a2f7e92",
    "3d166c1b0807397328f82f973b7617118b3c35d6435f4f85036bd8be2925268a": "d0d32032fad3470cc4801134d4bf4fafdf8bfc5bc805228ece5cc8dabe4f370e",
    "86e0f23ca7a6d06bf177436bf8d2a8462577a8f151d3bdc7380c63dcdef016a3": "8e5e7e5e2c6f677299d4a6081f20c5e7c2fb0fe17f18c0e0a4e5599bb01f8b1a"
}


# UTF-8 log streams change no SAM features. Complete-byte matching means
# any subsequent numerical edit still invalidates the affected cache.
LOGGING_ONLY = {
    # Worker diagnostics and UTF-8 output only.
    "17aa8fe0702554071c70b348eb3caea421c16dfd2051de52e30ade4be14138cf": "883d9dde808cf27c86611cb85f0e28ffcb3541639d417d2f68c4c7e1b2d00855",
    "db6fd57ca78c6dfab27142b9e99db207fcc1021933f1c4cfeb599c5fdad321ed": "c1abd10ec3143cfa7d7b97283a461fa858b73f55338cde7d7842cf030eff0b95",
    "141809da55236c2cbbf3f26f9e925362bcac6197d3883406347fa6b3ac7b7174": "319f211033a21d0fa1a83dd01a45676844df93cf95680e0d9fb7242883e3ba42"
}


# Download callback plumbing changes no MAMMA inference inputs.
# These aliases match complete reviewed bytes, never arbitrary later edits.
DOWNLOAD_PROGRESS_ONLY = {
    "c3b12bed270ffea56272e750b234e06c6c49ce7eea980d0520dd0c8180c517aa": "e98a7df6d9396ee5d8ef9411b76cf899497f6c873955812b18b7439376da2e0d",
    "8252ef60d906f1c36a8d3b832fbdf9da8204bedf66d3adecb55de52580121413": "5c90318cfc520bfad4f84d0239a47bdc38b95be14f2f3fc79baf9d9c7e9f32ba"
}


# RIFE opts into a separate MAMMA identity. The original FFmpeg command is unchanged.
DEFAULT_VIDEO_PREPARATION = {
    '8787f0a0f4542a45509f6af5215767ec4929b3430144643aa953f3261765627d':
    '8252ef60d906f1c36a8d3b832fbdf9da8204bedf66d3adecb55de52580121413',
}


# Camera adjustment is opt-in. Adjusted artifacts validate their transform separately.
CAMERA_ALIGNMENT_COMPAT = {
    "3bc1645352b6210898ff91eba2ac2936f19dac7323ea8f8dde4f4f0d0c8ca8e7": "6fb33f433ece03ef19099a86d803a31a2b67ac23c70aa95a892906afc20e4d7a",  # flow_correction.py
    "af842335ab58b275103d7ebc8d01bfe33a2c983b2f9c3a1731bb57a7f8942a8a": "7b25e1eb57ed810bdf995a918d7b7633e7e558c25f982ba273f7d64783105ec3",  # correction.py
    "5eb2b7e0dd378767aab348bb318dfaf7a6ab198f1ef92ee63189e93c88d4d923": "feec558f7957911972a548ac104d45bee277ef91fe998486dc19d9c4f65df8d3",  # mesh_data.py
}


# Finger smoothing is opt-in. Smoothed export bones follow the new corrected result.
FINGER_SMOOTHING_COMPAT = {
    "61a75f5de5cc14b9b2ce36fd8f3c44063ee42a0962a7ad4bf51b4f59f40f0902": "35be7304c000c4ee9eb68b6f8d9538134cd8a40f33583ab4c336c70f056fa6d5",  # worker.py
    "044a229561dbad3d393d1b1ed4a4ab4cf54d296f3e3638547ba51fba3767379a": "a39b8c258dd5fd9d406664910500a854a66c230914e33afeb4f371a68047845f",  # worker.py on main
    "e7011b3bff42b904a8f4afadbb8bb3d8fb6ce49cdc101cef6d5b355228644981": "bb049095a7188ddc31b5d5ab6133aaefb761c180f8e01c7b7dda36d7fb086c02",  # correction_settings.py
    "11e4f3b25391a661dc50411f50d509548d08019b39b000a03930ca52834c2a8d": "bb049095a7188ddc31b5d5ab6133aaefb761c180f8e01c7b7dda36d7fb086c02",
    "9dca043851da4059ab6c7026bec94b7ec9518bf4728acbc052d491546613876b": "6293c315aa11ab0bee8481d004bb77e0ffc1d05a193b40b29c2dd342ae511529",  # mixamo_data.py
    "73cd3c7178d0c1cf514d0f4d10d9a4325095689646df4e404f4a9c79aa931735": "6293c315aa11ab0bee8481d004bb77e0ffc1d05a193b40b29c2dd342ae511529",
    "b4fe1235ba68a52f03456a90cb27e3aa3419430b52b56aa50f3ffb7d5c652d4d": "987790a15c6fed5870cb73b77e049edcfcf8cad606ac2050bd709d48905df90b",  # flow_correction.py
}

# Only the generated mesh and rig filenames changed. Preserve inference
# fingerprints as well as exports with valid, readable receipts.
SHORT_PATH_COMPAT = {
    "312cdc3d71ab496596c145d989dbcd420d613d993a8be86688d56c9da8c20939": "c45358ee2277c2eadd8effea503a6b12d47fa14ed93ca12a3561ef003316c128",  # flow_export.py
    "006c6ccf6b5534ab6a6ca3f3bf6375edd6cb97536d53b0b714dd495e12a7dbf8": "5eb2b7e0dd378767aab348bb318dfaf7a6ab198f1ef92ee63189e93c88d4d923",  # mesh_data.py
    "779cd61a332072c592b0ff0bf98910d9097998e26b31fb38845f2065c2ae1ebc": "73cd3c7178d0c1cf514d0f4d10d9a4325095689646df4e404f4a9c79aa931735",  # mixamo_data.py
}


# Cross-platform plumbing (interpreter paths, process/link helpers, platform
# suffixes) changes no inference inputs; Windows retains its exact behavior.
# Complete-byte matching: any later numerical edit still invalidates caches.
PLATFORM_ONLY = {
    "ec0cb2c0e29e4746141964236799b4676fc7c25a792efea0843c810a51f06770": "eb4a4e67f8df329dc9420bb1c5f504e3a0ace7e2ecb8ccd330938feafd9dd149",  # worker.py
    "a59cfed9d994bb1acbb63fb281495e96e2c92576534c0122cdcfa66c680d9bf3": "fdf48257304fef91e41af3816b7c394640c87a9965a44f691003582e3fdce0bf",  # engines.py
    "215dfdd502a1ae6b562b70251c9a75e4b64e3d92e9c795618bd1160697c96064": "13d191648a5bbe7a8f2098d31728fa96fe1a2f29c45f1f0e7c8500cff88adf30",  # correction.py
    "6e10fe5da6b66c2e265f092f152f02cdfcf4fa7bbf6033c34ade38e57fd4c2d1": "7d1061f7f56e6c47a7a9660979616fb751dd8da36f39f0f4ed72a3b81135e04d",  # handflow_engine.py
    "aab43bd02a22353ac65248a6989f533ffd722e6948df78b64742bc91b405cdda": "b24ced5c67edee03d9801b7b680465187730d669c6cddba16e0cd90bded3e559",  # handflow.py
    "5311718b1cf07c94f348326ac9647bd5f399b4a77f3c4d595c1d54eda3102c4d": "0b0bb44c1e66ea1efe40e4d6115f3bae52d3809450c5c2156e82ab8bf54a92f8",  # exmr_backend.py
    "d6011d1fbee9dbce5ac2211d5612828f8d2b97616665cb3dbb23e384368b127f": "c2654b496a00deaa13dcb59b3e31f7fa55275e7953673a96066729fb41a00cc8",  # flow_hamer.py
    "5d2af63713d05b916c3f235dd04c8f92ae7bacb4bd49c2e7c530cfc4be9a388b": "987790a15c6fed5870cb73b77e049edcfcf8cad606ac2050bd709d48905df90b",  # flow_correction.py
    "8fa0b159c5567b2820a7ff19773a136057be0548ec4b223370b54cf043289522": "2e4533bdd021f57cc01baeb4c36ffe396d68ca512b743a5fd4d2cad158af65e7",  # gvhmr_preprocess.py
    "e8ca3741b472fc45d3443e308f07a481599b44d88c98d8e320bebd7e8eeeba05": "303a40d96c7d6ec12e583ea27f8bf5eda9fea01f27731435aef50a8e4444edab",  # mamma_pipeline.py
    "8c364e7e230a10620e2b27f55b2d23d8e550cc76f858b514d2bbe71f1454a4ee": "68ae06b6c230612066591c2380506dae6886b2ccb779d79c938ff14cb9894b0d",  # runtime_registry.py
    "6dcc75e04e5a3627c276ecf89a4d001027b77cc4722954b12b43814b33bc752f": "9c4e7109c3473ba125105590a6eeb14471fc864ccdc8bcf961a83285b44b4089",  # flow_backend adapter: flow_camera
    "b7336258609f29c720a1a070daf040116e83df8c37b6b90e53e25896b0e60370": "543243a8d9f57341623cb8bdf399b4d1265ab7df8769628f3121a47614be3c17",  # flow_backend adapter: flow_features
    "e4a69f47ba917672dce98eb11b924c7ff04eebc3af215b3acf5f88623c6b65aa": "489eee7dfe0b46f91bf11248592cf69fe670254a862e9226c36a9eae3960d8d7",  # flow_backend adapter: flowhmr
}


def alias(digest):
    """Identity value of reviewed source bytes; any other digest is its own identity."""
    if digest in PLATFORM_ONLY:
        return PLATFORM_ONLY[digest]
    digest = SHORT_PATH_COMPAT.get(digest, digest)
    digest = FINGER_SMOOTHING_COMPAT.get(digest, digest)
    digest = CAMERA_ALIGNMENT_COMPAT.get(digest, digest)
    digest = DEFAULT_VIDEO_PREPARATION.get(digest, digest)
    return DOWNLOAD_PROGRESS_ONLY.get(digest, LOGGING_ONLY.get(digest, POLICY_ONLY.get(digest, digest)))


def code_hash(path):
    return alias(sha256(path))
