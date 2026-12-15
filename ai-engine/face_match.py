"""Safety check for the talking-photo feature. Runs in its own env (insightface).
Usage: python face_match.py photo.jpg selfie.jpg  -> prints JSON {similarity, age} or {error}."""
import json, sys

import cv2
import numpy as np
from insightface.app import FaceAnalysis


def one_face(app, path, label):
    img = cv2.imread(path)
    if img is None:
        print(json.dumps({"error": f"The {label} could not be read."}))
        sys.exit(0)
    faces = app.get(img)
    if len(faces) != 1:
        print(json.dumps({"error": f"The {label} must show exactly one face (found {len(faces)})."}))
        sys.exit(0)
    return faces[0]


app = FaceAnalysis(name="buffalo_l", providers=["CPUExecutionProvider"])
app.prepare(ctx_id=-1, det_size=(640, 640))
photo, selfie = one_face(app, sys.argv[1], "photo"), one_face(app, sys.argv[2], "selfie")
print(json.dumps({"similarity": float(np.dot(photo.normed_embedding, selfie.normed_embedding)),
                  "age": float(min(photo.age, selfie.age))}))
