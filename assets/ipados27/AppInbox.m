// SPDX-License-Identifier: GPL-3.0-or-later
// UniXNU app inbox: installs IPAs staged in /private/var/ngpu/appsync-inbox and
// IPAs announced by a small JSON job file fetched over HTTPS.
#import <Foundation/Foundation.h>
#import <CommonCrypto/CommonDigest.h>
#import <dispatch/dispatch.h>
#import <spawn.h>
#import <sys/wait.h>
#import <unistd.h>
#import <stdio.h>
#include <stdarg.h>
#import <string.h>
#import <errno.h>

extern char **environ;

#define INBOX_DIR "/private/var/ngpu/appsync-inbox"
#define STATE_DIR "/private/var/ngpu/appinbox"
#define STATE_FILE "/private/var/ngpu/appinbox/state.plist"
#define TMP_DIR "/private/var/tmp/appinbox"
#define APPINST "/usr/libexec/unixnu-appinst"
#define JOB_URL "https://raw.githubusercontent.com/LKing-sudo/UniXNU-tb710fu-ipados/ipados-27/inbox/job.json"
#define POLL_SECONDS 15

static NSMutableDictionary *gState;
static NSMutableSet *gInstalled;
static NSString *gLastJob;
static NSString *gFailedJob;
static NSTimeInterval gFailedAt;

static void logline(NSString *format, ...)
{
    va_list args;
    va_start(args, format);
    NSString *message = [[NSString alloc] initWithFormat:format arguments:args];
    va_end(args);
    fprintf(stderr, "[appinbox] %s\n", message.UTF8String);
    fflush(stderr);
}

static NSString *sha256File(NSString *path)
{
    NSInputStream *stream = [NSInputStream inputStreamWithFileAtPath:path];
    if (stream == nil) return nil;
    [stream open];
    if (stream.streamStatus == NSStreamStatusError) {
        [stream close];
        return nil;
    }
    CC_SHA256_CTX context;
    CC_SHA256_Init(&context);
    uint8_t buffer[65536];
    for (;;) {
        NSInteger count = [stream read:buffer maxLength:sizeof(buffer)];
        if (count < 0) {
            [stream close];
            return nil;
        }
        if (count == 0) break;
        CC_SHA256_Update(&context, buffer, (CC_LONG)count);
    }
    [stream close];
    unsigned char digest[CC_SHA256_DIGEST_LENGTH];
    CC_SHA256_Final(digest, &context);
    NSMutableString *hex = [NSMutableString stringWithCapacity:CC_SHA256_DIGEST_LENGTH * 2];
    for (int i = 0; i < CC_SHA256_DIGEST_LENGTH; i++) {
        [hex appendFormat:@"%02x", digest[i]];
    }
    return hex;
}

static void saveState(void)
{
    gState[@"installed"] = [gInstalled allObjects];
    if (gLastJob != nil) gState[@"last_job"] = gLastJob;
    NSData *data = [NSPropertyListSerialization dataWithPropertyList:gState
        format:NSPropertyListXMLFormat_v1_0 options:0 error:NULL];
    if (data != nil) {
        [data writeToFile:@STATE_FILE atomically:YES];
    }
}

static NSData *fetchData(NSURL *url, NSTimeInterval timeout, NSError **error)
{
    NSMutableURLRequest *request = [NSMutableURLRequest requestWithURL:url
        cachePolicy:NSURLRequestReloadIgnoringLocalAndRemoteCacheData timeoutInterval:timeout];
    [request setValue:@"no-cache" forHTTPHeaderField:@"Cache-Control"];
    dispatch_semaphore_t semaphore = dispatch_semaphore_create(0);
    __block NSData *result = nil;
    __block NSError *failure = nil;
    NSURLSessionDataTask *task = [[NSURLSession sharedSession]
        dataTaskWithRequest:request
        completionHandler:^(NSData *data, NSURLResponse *response, NSError *err) {
            if (err != nil) {
                failure = err;
            } else if ([response isKindOfClass:[NSHTTPURLResponse class]] &&
                       [(NSHTTPURLResponse *)response statusCode] != 200) {
                failure = [NSError errorWithDomain:@"org.unixnu.appinbox"
                    code:[(NSHTTPURLResponse *)response statusCode] userInfo:nil];
            } else {
                result = data;
            }
            dispatch_semaphore_signal(semaphore);
        }];
    [task resume];
    long waited = dispatch_semaphore_wait(semaphore,
        dispatch_time(DISPATCH_TIME_NOW, (int64_t)((timeout + 5.0) * NSEC_PER_SEC)));
    if (waited != 0) {
        [task cancel];
        if (error != NULL) {
            *error = [NSError errorWithDomain:@"org.unixnu.appinbox" code:ETIMEDOUT userInfo:nil];
        }
        return nil;
    }
    if (error != NULL) *error = failure;
    return result;
}

static BOOL downloadFile(NSURL *url, NSString *destination, NSTimeInterval timeout, NSError **error)
{
    NSMutableURLRequest *request = [NSMutableURLRequest requestWithURL:url
        cachePolicy:NSURLRequestReloadIgnoringLocalAndRemoteCacheData timeoutInterval:timeout];
    [request setValue:@"no-cache" forHTTPHeaderField:@"Cache-Control"];
    dispatch_semaphore_t semaphore = dispatch_semaphore_create(0);
    __block BOOL success = NO;
    __block NSError *failure = nil;
    NSURLSessionDownloadTask *task = [[NSURLSession sharedSession]
        downloadTaskWithRequest:request
        completionHandler:^(NSURL *location, NSURLResponse *response, NSError *err) {
            if (err != nil) {
                failure = err;
            } else if ([response isKindOfClass:[NSHTTPURLResponse class]] &&
                       [(NSHTTPURLResponse *)response statusCode] != 200) {
                failure = [NSError errorWithDomain:@"org.unixnu.appinbox"
                    code:[(NSHTTPURLResponse *)response statusCode] userInfo:nil];
            } else if (location != nil) {
                NSFileManager *files = NSFileManager.defaultManager;
                [files removeItemAtPath:destination error:NULL];
                if ([files moveItemAtURL:location toURL:[NSURL fileURLWithPath:destination] error:&failure]) {
                    success = YES;
                }
            }
            dispatch_semaphore_signal(semaphore);
        }];
    [task resume];
    long waited = dispatch_semaphore_wait(semaphore,
        dispatch_time(DISPATCH_TIME_NOW, (int64_t)((timeout + 5.0) * NSEC_PER_SEC)));
    if (waited != 0) {
        [task cancel];
        if (error != NULL) {
            *error = [NSError errorWithDomain:@"org.unixnu.appinbox" code:ETIMEDOUT userInfo:nil];
        }
        return NO;
    }
    if (error != NULL) *error = failure;
    return success;
}

static int installIPA(NSString *path)
{
    if (![[NSFileManager defaultManager] isExecutableFileAtPath:@APPINST]) {
        logline(@"installer missing at %s", APPINST);
        return -1;
    }
    pid_t pid = 0;
    char *arguments[] = { (char *)APPINST, (char *)path.UTF8String, NULL };
    int rc = posix_spawn(&pid, APPINST, NULL, NULL, arguments, environ);
    if (rc != 0) {
        logline(@"posix_spawn(%s) failed: %d", APPINST, rc);
        return -1;
    }
    int status = 0;
    while (waitpid(pid, &status, 0) < 0) {
        if (errno != EINTR) {
            logline(@"waitpid failed: %d", errno);
            return -1;
        }
    }
    if (WIFEXITED(status)) return WEXITSTATUS(status);
    if (WIFSIGNALED(status)) return 128 + WTERMSIG(status);
    return -1;
}

static void installStaged(void)
{
    NSArray *names = [[NSFileManager defaultManager] contentsOfDirectoryAtPath:@INBOX_DIR error:NULL];
    for (NSString *name in [names sortedArrayUsingSelector:@selector(compare:)]) {
        if (![name hasSuffix:@".ipa"]) continue;
        NSString *path = [@INBOX_DIR stringByAppendingPathComponent:name];
        NSString *digest = sha256File(path);
        if (digest == nil) continue;
        NSString *key = [NSString stringWithFormat:@"inbox:%@:%@", name, digest];
        if ([gInstalled containsObject:key]) continue;
        logline(@"installing staged %@ (%@)", name, digest);
        int rc = installIPA(path);
        if (rc == 0) {
            [gInstalled addObject:key];
            saveState();
            logline(@"installed staged %@", name);
        } else {
            logline(@"staged %@ failed rc=%d", name, rc);
        }
    }
}

static void pollJob(void)
{
    NSString *address = [NSString stringWithFormat:@"%s?t=%lld", JOB_URL,
        (long long)[NSDate date].timeIntervalSince1970];
    NSError *error = nil;
    NSData *data = fetchData([NSURL URLWithString:address], 15.0, &error);
    if (data == nil) {
        if (error.code != 404 && error.code != 22) {
            logline(@"job fetch failed: %@", error.localizedDescription);
        }
        return;
    }
    id parsed = [NSJSONSerialization JSONObjectWithData:data options:0 error:&error];
    if (![parsed isKindOfClass:[NSDictionary class]]) return;
    NSDictionary *job = parsed;
    NSString *jobId = [job[@"id"] isKindOfClass:[NSString class]] ? job[@"id"] : nil;
    NSString *addressString = [job[@"url"] isKindOfClass:[NSString class]] ? job[@"url"] : nil;
    if (jobId.length == 0 || addressString.length == 0) return;
    if ([jobId isEqualToString:gLastJob]) return;
    NSTimeInterval now = [NSDate date].timeIntervalSince1970;
    if ([jobId isEqualToString:gFailedJob] && now - gFailedAt < 60.0) return;
    NSString *name = [job[@"name"] isKindOfClass:[NSString class]] ? job[@"name"] : @"App.ipa";
    name = name.lastPathComponent;
    if (name.length == 0) name = @"App.ipa";
    NSString *destination = [@TMP_DIR stringByAppendingPathComponent:
        [NSString stringWithFormat:@"%@-%@", jobId, name]];
    destination = [destination stringByReplacingOccurrencesOfString:@"/" withString:@"_"];
    if (!downloadFile([NSURL URLWithString:addressString], destination, 900.0, &error)) {
        gFailedJob = jobId;
        gFailedAt = now;
        logline(@"job %@ download failed: %@", jobId, error.localizedDescription);
        return;
    }
    NSString *expected = nil;
    if ([job[@"sha256"] isKindOfClass:[NSString class]]) {
        expected = [job[@"sha256"] lowercaseString];
    }
    if (expected.length == 64) {
        NSString *actual = sha256File(destination);
        if (![actual isEqualToString:expected]) {
            [[NSFileManager defaultManager] removeItemAtPath:destination error:NULL];
            gFailedJob = jobId;
            gFailedAt = now;
            logline(@"job %@ sha256 mismatch (%@ != %@)", jobId, actual, expected);
            return;
        }
    }
    logline(@"installing job %@ %@", jobId, name);
    int rc = installIPA(destination);
    [[NSFileManager defaultManager] removeItemAtPath:destination error:NULL];
    if (rc == 0) {
        gLastJob = jobId;
        saveState();
        logline(@"installed job %@ %@", jobId, name);
    } else {
        gFailedJob = jobId;
        gFailedAt = now;
        logline(@"job %@ failed rc=%d", jobId, rc);
    }
}

static void tick(void)
{
    installStaged();
    pollJob();
}

int main(void)
{
    @autoreleasepool {
        NSFileManager *files = NSFileManager.defaultManager;
        [files createDirectoryAtPath:@STATE_DIR withIntermediateDirectories:YES attributes:nil error:NULL];
        [files createDirectoryAtPath:@TMP_DIR withIntermediateDirectories:YES attributes:nil error:NULL];
        gState = [NSMutableDictionary dictionary];
        NSData *saved = [NSData dataWithContentsOfFile:@STATE_FILE];
        if (saved != nil) {
            id parsed = [NSPropertyListSerialization propertyListWithData:saved
                options:NSPropertyListImmutable format:NULL error:NULL];
            if ([parsed isKindOfClass:[NSDictionary class]]) gState = [parsed mutableCopy];
        }
        gInstalled = [NSMutableSet set];
        id list = gState[@"installed"];
        if ([list isKindOfClass:[NSArray class]]) [gInstalled addObjectsFromArray:list];
        gLastJob = [gState[@"last_job"] isKindOfClass:[NSString class]] ? gState[@"last_job"] : nil;
        logline(@"started last_job=%@ staged=%lu", gLastJob ?: @"(none)", (unsigned long)gInstalled.count);
        dispatch_async(dispatch_get_global_queue(QOS_CLASS_UTILITY, 0), ^{
            for (;;) {
                @autoreleasepool {
                    tick();
                }
                sleep(POLL_SECONDS);
            }
        });
        dispatch_main();
    }
    return 0;
}
