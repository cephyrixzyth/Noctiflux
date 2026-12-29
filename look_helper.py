"""Finds things and faces in pictures, in its own process. Reads JPEG pictures with their length in front, writes a line of JSON for each."""
import base64
import json
import os
import struct
import sys

import cv2
import numpy

SIZE = 640
THINGS = ("person,bicycle,car,motorcycle,airplane,bus,train,truck,boat,traffic light,fire hydrant,stop sign,parking meter,bench,bird,cat,dog,horse,sheep,cow,elephant,bear,zebra,giraffe,"
          "backpack,umbrella,handbag,tie,suitcase,frisbee,skis,snowboard,sports ball,kite,baseball bat,baseball glove,skateboard,surfboard,tennis racket,bottle,wine glass,cup,fork,knife,spoon,bowl,"
          "banana,apple,sandwich,orange,broccoli,carrot,hot dog,pizza,donut,cake,chair,couch,potted plant,bed,dining table,toilet,television,laptop,mouse,remote,keyboard,cell phone,microwave,oven,"
          "toaster,sink,refrigerator,book,clock,vase,scissors,teddy bear,hair dryer,toothbrush").split(",")


def content(path):
    """The model itself, because OpenCV goes by the ending of a name, and these files have none."""
    return numpy.fromfile(path, numpy.uint8)


def grid():
    places, steps = [], []
    for step in (8, 16, 32):
        side = SIZE // step
        rows, columns = numpy.meshgrid(numpy.arange(side), numpy.arange(side), indexing="ij")
        places.append(numpy.stack((columns, rows), 2).reshape(-1, 2))
        steps.append(numpy.full((side * side, 1), step))
    return numpy.concatenate(places), numpy.concatenate(steps)


class Things:
    def __init__(self, model):
        self.net = cv2.dnn.readNetFromONNX(content(model))
        self.places, self.steps = grid()

    def __call__(self, picture):
        """The certainty of each kind of thing in the picture, by name."""
        height, width = picture.shape[:2]
        ratio = min(SIZE / height, SIZE / width)
        small = cv2.resize(picture, (max(1, int(width * ratio)), max(1, int(height * ratio))))
        square = numpy.full((SIZE, SIZE, 3), 114, numpy.uint8)
        square[:small.shape[0], :small.shape[1]] = small
        self.net.setInput(cv2.cvtColor(square, cv2.COLOR_BGR2RGB).astype(numpy.float32).transpose(2, 0, 1)[None])
        found = self.net.forward().reshape(-1, 5 + len(THINGS))
        best = (found[:, 4:5] * found[:, 5:]).max(0)
        return {name: round(float(score), 3) for name, score in zip(THINGS, best) if score >= .5}


class Faces:
    def __init__(self, finder, marker):
        self.finder, self.marker = cv2.FaceDetectorYN.create("onnx", content(finder), numpy.empty(0, numpy.uint8), (320, 320), .8, .3, 50), cv2.FaceRecognizerSF.create("onnx", content(marker), numpy.empty(0, numpy.uint8))

    def __call__(self, picture):
        height, width = picture.shape[:2]
        self.finder.setInputSize((width, height))
        result = []
        found = self.finder.detect(picture)[1] if min(height, width) >= 32 else None
        for face in () if found is None else found:
            left, top, across, down = (float(value) for value in face[:4])
            # A face of fewer points cannot be told from others.
            if min(across, down) < 40:
                continue
            marks = self.marker.feature(self.marker.alignCrop(picture, face)).flatten().astype(numpy.float32)
            marks /= numpy.linalg.norm(marks) or 1
            room = .25 * max(across, down)
            part = picture[max(0, int(top - room)):int(top + down + room), max(0, int(left - room)):int(left + across + room)]
            scale = 112 / max(part.shape[:2])
            made = cv2.imencode(".jpg", cv2.resize(part, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA), [cv2.IMWRITE_JPEG_QUALITY, 80])[1]
            result.append({"score": round(float(face[14]), 3), "size": int(min(across, down)), "marks": base64.b64encode(marks.tobytes()).decode(), "picture": base64.b64encode(made.tobytes()).decode()})
        return result


def main(things, finder, marker):
    cv2.setNumThreads(max(1, min(4, (os.cpu_count() or 2) // 2)))
    things, faces = Things(things) if things != "-" else None, Faces(finder, marker) if finder != "-" else None
    source, target = sys.stdin.buffer, sys.stdout
    print(json.dumps("ready"), file=target, flush=True)
    while len(head := source.read(4)) == 4:
        picture = cv2.imdecode(numpy.frombuffer(source.read(struct.unpack(">I", head)[0]), numpy.uint8), cv2.IMREAD_COLOR)
        found = {} if picture is None else {**({"things": things(picture)} if things else {}), **({"faces": faces(picture)} if faces else {})}
        print(json.dumps(found), file=target, flush=True)


if __name__ == "__main__":
    main(*sys.argv[1:])
