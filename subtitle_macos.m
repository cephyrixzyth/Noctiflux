#import <Foundation/Foundation.h>
#import <Vision/Vision.h>
#import <NaturalLanguage/NaturalLanguage.h>
int main(int argc, char **argv) {
    @autoreleasepool {
        if (argc < 3) return 2;
        NSString *action = @(argv[1]);
        NSURL *url = [NSURL fileURLWithPath:@(argv[2])];
        NSError *error = nil;
        if ([action isEqualToString:@"ocr"]) {
            VNRecognizeTextRequest *request = [[VNRecognizeTextRequest alloc] init];
            request.recognitionLevel = VNRequestTextRecognitionLevelAccurate;
            if (argc == 4) request.recognitionLanguages = @[@(argv[3])];
            VNImageRequestHandler *handler = [[VNImageRequestHandler alloc] initWithURL:url options:@{}];
            if (![handler performRequests:@[request] error:&error]) return 3;
            for (VNRecognizedTextObservation *obs in request.results) {
                VNRecognizedText *text = [[obs topCandidates:1] firstObject];
                if (text) puts(text.string.UTF8String);
            }
            return 0;
        }
        if ([action isEqualToString:@"language"]) {
            NSString *input = [NSString stringWithContentsOfURL:url encoding:NSUTF8StringEncoding error:&error];
            if (!input) return 3;
            NLLanguageRecognizer *recognizer = [[NLLanguageRecognizer alloc] init];
            [recognizer processString:input];
            NSString *lang = recognizer.dominantLanguage;
            NSDictionary *scores = [recognizer languageHypothesesWithMaximum:1];
            NSDictionary *result = @{@"language":lang ?: @"und", @"confidence":lang ? scores[lang] ?: @0 : @0};
            NSData *json = [NSJSONSerialization dataWithJSONObject:result options:0 error:&error];
            if (!json) return 3;
            fwrite(json.bytes,1,json.length,stdout);
            return 0;
        }
        return 2;
    }
}
